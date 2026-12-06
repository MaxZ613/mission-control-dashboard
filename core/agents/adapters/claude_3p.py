"""Stage 3 A3d: the user's enterprise Claude desktop install (%LOCALAPPDATA%\\Claude-3p, API-billed), read-only.

Its sessions run in the app's agent mode: each one keeps its own `.claude` folder, so the collector watches many roots:

    Claude-3p\\local-agent-mode-sessions\\<acct8>\\<org8>\\
        local_<uuid>.json                         a session index entry (the desktop-index adapter, its allowlist)
        <sid8>\\.claude\\projects\\...              transcripts (the transcript adapter, its own per-file scope)
        <sid8>\\.claude\\sessions\\<name>.json      the live registry (the registry adapter; a .key name cannot match)
        usage-ledger\\<YYYY-MM-DD>.ndjson          the daily usage ledger: NUMBERS ONLY (UsageLedgerAdapter below)
    Claude-3p\\claude-code-sessions\\**\\local_<uuid>.json, ~\\.claude-desktop-lab\\claude-code-sessions\\**   Code-tab index

Never opened, listed beyond what discovery needs, or followed: ccd-session-secrets\\, audit.jsonl, host-cwd\\, outputs\\,
uploads\\, uploads-tmp\\, memory\\, .claude\\backups\\, .claude\\plugins\\, cowork_account_settings.json, config.json,
claude_desktop_config.json, browser-profile folders, the bundled claude-code\\ and claude-code-vm\\ binaries. Discovery
lists exactly: Claude-3p\\local-agent-mode-sessions, each <acct8> in it, each <org8> in that (the names of what is there;
nothing in it is opened except a `local_<uuid>.json` and the usage-ledger folder's dated files), and stats
<sid8>\\.claude directly. Every scope rule is a regex fullmatch on the path relative to its base; every folder of a root's
chain is lstat'ed again before a file below it is opened: a link or junction anywhere refuses the root.

Every run from these roots has the agent kind `claude-code-3p` (schema.AGENT_KIND_3P): its own run ids, billing "api" by
default (prices.DEFAULT_BILLING) and the label "Claude (enterprise)". Nothing here writes anything anywhere.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import stat
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .. import schema
from ..cursor import HEAD_BYTES, Cursor, head_hash
from ..redact import VERSION as REDACTION_VERSION
from ..salt import Salt
from ..store import ms_to_ts, to_ts, utc_now
from . import _fileio
from .claude_registry import RACY_S  # the registry's own rule: an mtime this recent is not trusted

log = logging.getLogger("core.agents.adapters.claude_3p")

AGENT_KIND = schema.AGENT_KIND_3P
BASE_DIR = "Claude-3p"  # under %LOCALAPPDATA%
LAB_DIR = ".claude-desktop-lab"  # under the user's home: a second install's Code-tab index
AGENT_MODE = "local-agent-mode-sessions"
MAX_ROOTS = 128  # session roots watched at most (the most recently changed); the rest are skipped and counted. A8: 128
# (was 256, which A3d measured over the idle budget). 128 alone does not meet the budget at 1500 transcripts; the
# root count is not what decides it there (docs/briefs/s3-a8-report.md, "The budget")
RECENT_S = 300.0  # A3d review L1: a sessions/ entry written this recently touches its root (= EXTRA_ACTIVE_S)
IDLE_POLL_S = 30.0  # a session root's registry with no live run is polled this often (a live one: every poll)
RESCAN_S = 30.0  # new or removed session roots are found this often (the A7 idle budget: a listing, not a poll)

_HEX8 = r"[0-9a-f]{8}"
ORG_RX = re.compile(rf"{AGENT_MODE}/{_HEX8}/{_HEX8}")
SESSION_ROOT_RX = re.compile(rf"{AGENT_MODE}/{_HEX8}/{_HEX8}/{_HEX8}/\.claude")
LEDGER_RX = re.compile(rf"{AGENT_MODE}/{_HEX8}/{_HEX8}/usage-ledger/[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}\.ndjson")
HEX8_RX = re.compile(_HEX8)
LEDGER_NAME_RX = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.ndjson")  # ASCII digits only (review R7)


def _real_dir(path) -> bool:
    """An existing folder that is not a link or junction (lstat: never followed)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return not _fileio.is_link(st) and stat.S_ISDIR(st.st_mode)


def _entries(path) -> list:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


chain_ok = _fileio.chain_ok  # every folder of a root's chain: a plain folder, no link or junction


@dataclass(frozen=True)
class SessionRoot:
    """One agent-mode session's `.claude` folder."""
    key: str  # "3p:<rel>": part of the cursor ids (inside a salted HMAC), so two sessions' cursors never collide
    rel: str  # posix path relative to the Claude-3p folder (SESSION_ROOT_RX)
    path: Path
    chain: tuple  # the folders from Claude-3p down to .claude, re-checked before every open
    mtime_ns: int = 0


@dataclass(frozen=True)
class OrgDir:
    rel: str  # ORG_RX
    path: Path
    chain: tuple


@dataclass
class WatchStats:
    rescans: int = 0
    base_absent: int = 0  # rescans that found no Claude-3p\local-agent-mode-sessions folder
    orgs: int = 0
    roots: int = 0  # session roots watched after the last rescan
    roots_skipped: int = 0  # more than MAX_ROOTS at the last rescan: the oldest are not watched
    links_refused: int = 0  # a link or junction met while discovering (total)
    roots_added: int = 0
    roots_dropped: int = 0
    present: int = 0  # 1 when the last rescan found the agent-mode folder

    def as_counts(self) -> dict[str, int]:
        return dict(vars(self))


class RootWatch:
    """The agent-mode session roots under one Claude-3p folder, found again every RESCAN_S. One instance is shared by the
    transcript, registry, index and ledger adapters (one listing per rescan). Runs on the collector's writer thread."""

    def __init__(self, base: Path, *, max_roots: int = MAX_ROOTS, rescan_s: float = RESCAN_S, mono=time.monotonic):
        self.base = Path(base)
        self.max_roots = max_roots
        self.rescan_s = rescan_s
        self.mono = mono
        self.stats = WatchStats()
        self._roots: list[SessionRoot] = []
        self._orgs: list[OrgDir] = []
        self._next = -1e18
        self._present = False
        self.generation = 0  # bumped when the set of roots changes (the registry wrapper rebuilds its children)
        self._touches: dict[str, int] = {}  # A3d budget: root key -> how often its registry child saw activity

    def touch(self, key: str) -> None:
        """A3d (the idle budget): the registry wrapper saw activity in this root (a live run, or a changed or racy
        sessions/ listing). The transcript adapter lists a touched root again at once instead of at its idle backstop."""
        self._touches[key] = self._touches.get(key, 0) + 1

    def touches(self, key: str) -> int:
        return self._touches.get(key, 0)

    def roots(self) -> list[SessionRoot]:
        self._maybe_rescan()
        return list(self._roots)

    def orgs(self) -> list[OrgDir]:
        self._maybe_rescan()
        return list(self._orgs)

    def rescan_now(self) -> None:
        self._next = -1e18
        self._maybe_rescan()

    def _maybe_rescan(self) -> None:
        now = self.mono()
        if now < self._next:
            return
        self._next = now + self.rescan_s
        orgs, roots, skipped = self._scan()
        before = {r.key for r in self._roots}
        after = {r.key for r in roots}
        self.stats.rescans += 1
        self.stats.orgs, self.stats.roots, self.stats.roots_skipped = len(orgs), len(roots), skipped
        self.stats.present = int(self._present)
        self.stats.roots_added += len(after - before)
        self.stats.roots_dropped += len(before - after)
        if after != before:
            self.generation += 1
        self._orgs, self._roots = orgs, roots

    def _scan(self) -> tuple[list[OrgDir], list[SessionRoot], int]:
        modes = self.base / AGENT_MODE
        self._present = False
        if not _real_dir(self.base) or not _real_dir(modes):
            if self.base.exists() or modes.exists():
                self.stats.links_refused += _is_link_path(self.base) + _is_link_path(modes)
            self.stats.base_absent += 1
            return [], [], 0
        self._present = True
        orgs: list[OrgDir] = []
        for acct in _entries(modes):
            if not HEX8_RX.fullmatch(acct.name):
                continue
            if not _real_dir(acct.path):
                self.stats.links_refused += _is_link_path(acct.path)
                continue
            for org in _entries(acct.path):
                if not HEX8_RX.fullmatch(org.name):
                    continue
                if not _real_dir(org.path):
                    self.stats.links_refused += _is_link_path(org.path)
                    continue
                rel = f"{AGENT_MODE}/{acct.name}/{org.name}"
                if ORG_RX.fullmatch(rel):
                    orgs.append(OrgDir(rel, Path(org.path), (self.base, modes, Path(acct.path), Path(org.path))))
        found: list[SessionRoot] = []
        for org in orgs:
            for sid in _entries(org.path):  # names only: nothing in an org folder is opened here
                if not HEX8_RX.fullmatch(sid.name):
                    continue
                claude = os.path.join(sid.path, ".claude")
                if not _real_dir(sid.path) or not _real_dir(claude):
                    self.stats.links_refused += _is_link_path(sid.path) + _is_link_path(claude)
                    continue
                rel = f"{org.rel}/{sid.name}/.claude"
                if not SESSION_ROOT_RX.fullmatch(rel):
                    continue
                mtime = _newest_mtime(claude)
                if mtime is None:
                    continue
                found.append(SessionRoot(f"3p:{rel}", rel, Path(claude), (*org.chain, Path(sid.path), Path(claude)),
                                         mtime))
        skipped = max(0, len(found) - self.max_roots)
        if skipped:
            found = sorted(found, key=lambda r: (r.mtime_ns, r.rel), reverse=True)[:self.max_roots]  # the newest stay
        return orgs, sorted(found, key=lambda r: r.rel), skipped


def _newest_mtime(claude: str) -> int | None:
    """A root's age for the cap (review R4): the newest of .claude, .claude/sessions and .claude/projects (a new session
    file or project folder changes the last two; .claude alone changes only when an entry directly in it does)."""
    try:
        newest = os.lstat(claude).st_mtime_ns
    except OSError:
        return None
    for name in ("sessions", "projects"):
        try:
            newest = max(newest, os.lstat(os.path.join(claude, name)).st_mtime_ns)
        except OSError:
            pass
    return newest


def _is_link_path(path) -> int:
    try:
        return int(_fileio.is_link(os.lstat(path)))
    except OSError:
        return 0


# --- the registry, one adapter per session root -----------------------------------------------------------------------------
def _error_count(adapter) -> int:
    """A child's failed polls so far (a caught exception, or a listing that failed): a poll that adds one is not settled."""
    stats = adapter.stats
    return sum(stats.errors.values()) + stats.listing_errors


class _MergedStats:
    """The collector reads adapter.stats.as_counts(adapter.sanitizer): the sum over the main and every child adapter."""

    def __init__(self, owner: "MultiRootRegistry"):
        self.owner = owner

    def as_counts(self, _sanitizer=None) -> dict[str, int]:
        total: Counter = Counter()
        for adapter in self.owner.adapters():
            total.update(adapter.stats.as_counts(adapter.sanitizer))
        total.update({f"roots.{k}": v for k, v in self.owner.watch.stats.as_counts().items()})
        total["roots.idle_skipped"] = self.owner.stats_skipped
        return dict(total)


class MultiRootRegistry:
    """The main registry adapter (~/.claude) plus one per agent-mode session root (agent kind claude-code-3p, its own state
    cursor). A root that disappeared keeps its adapter until that adapter has ended every run it saw live (the folder is
    gone, so its live runs end like any removed registry file); then it is dropped."""

    def __init__(self, main, watch: RootWatch, factory):
        self.main = main
        self.watch = watch
        self.factory = factory  # SessionRoot -> a ClaudeRegistryAdapter for it
        self.children: dict[str, object] = {}
        self._gone: dict[str, object] = {}  # roots no longer listed whose adapters still have live runs
        self._due: dict[str, float] = {}  # A3d review R2: when a child with no live runs is polled next
        self._stamps: dict[str, tuple] = {}  # A3d budget: an idle child's sessions/ listing at its last full poll
        self._prefix_ok: dict[tuple, bool] = {}  # this poll's chain checks of the shared org prefixes
        self.wall = time.time  # the racy check's clock (tests replace it)
        self.sanitizer = None
        self.stats = _MergedStats(self)
        self.stats_skipped = 0  # idle children skipped by an unchanged listing (roots.idle_skipped in the stats)

    def adapters(self) -> list:
        return [self.main, *self.children.values(), *self._gone.values()]

    @property
    def live_run_ids(self) -> frozenset:
        out = set(getattr(self.main, "live_run_ids", frozenset()))
        for adapter in (*self.children.values(), *self._gone.values()):
            out |= adapter.live_run_ids
        return frozenset(out)

    def forget_emitted(self) -> None:
        self._stamps.clear()  # after a wipe every child is read in full again
        for adapter in self.adapters():
            adapter.forget_emitted()

    def _listing_stamp(self, adapter) -> tuple | None:
        """A3d (the idle budget, measured: 256 idle children re-reading their files every 30 s cost ~1.2 % of one core):
        (name, size, mtime_ns) of every entry in the child's sessions/ folder, from one directory listing (no file is
        opened). None (= poll in full) when the chain or the folder is not a plain folder chain, the listing fails, or an
        entry's mtime is within RACY_S (a same-size rewrite in the same clock tick keeps the stamp)."""
        folder = Path(adapter.root) / "sessions"
        chain = tuple(adapter.chain)
        prefix = chain[:-2]  # the Claude-3p folder down to the org: shared by every root of that org, checked once a poll
        if prefix not in self._prefix_ok:
            self._prefix_ok[prefix] = chain_ok(prefix)
        if not self._prefix_ok[prefix] or not chain_ok((*chain[-2:], folder)):
            return None
        try:
            with os.scandir(folder) as it:
                entries = sorted((e.name, e.stat(follow_symlinks=False)) for e in it)
        except OSError:
            return None
        racy = self.wall() - RACY_S
        if any(st.st_mtime_ns / 1e9 >= racy for _, st in entries):
            return None
        recent = self.wall() - RECENT_S
        if any(st.st_mtime_ns / 1e9 >= recent for _, st in entries):
            self.watch.touch(adapter.root_key)  # review L1: a status written lately: its transcripts may be growing
        return tuple((name, st.st_size, st.st_mtime_ns) for name, st in entries)

    def _sync(self) -> None:
        roots = {r.key: r for r in self.watch.roots()}
        for key in list(self.children):
            if key not in roots:
                self._gone[key] = self.children.pop(key)
        for key, root in roots.items():
            if key not in self.children:
                self.children[key] = self._gone.pop(key, None) or self.factory(root)

    def poll(self, get_cursor, *, force_flush: bool = False):
        self._sync()
        yield from self.main.poll(get_cursor, force_flush=force_flush)
        now = self.watch.mono()
        for key in [k for k in self._due if k not in self.children]:
            del self._due[key]
        for key in [k for k in self._stamps if k not in self.children]:
            del self._stamps[key]
        self._prefix_ok = {}  # checked again on every poll
        for key, adapter in sorted(self.children.items()):
            # a child with live runs every poll (status changes); an idle one at most every IDLE_POLL_S, or at once
            # when it is new (review R2: 256 idle roots polled every 1.5 s broke the idle budget)
            live = bool(adapter.live_run_ids)
            if live or force_flush or now >= self._due.get(key, -1e18):
                self._due[key] = now + IDLE_POLL_S
                # A3d budget: an idle child whose sessions/ listing is unchanged since its last full poll is skipped:
                # with no live run and no file changed, a full poll could only re-read what it already read
                stamp = None if live or force_flush else self._listing_stamp(adapter)
                if stamp is not None and self._stamps.get(key) == stamp:
                    self.stats_skipped += 1
                    continue
                self._stamps.pop(key, None)
                self.watch.touch(key)  # live, changed, racy or new: its transcripts may have changed too
                errors = _error_count(adapter)
                emitted = False
                for batch in adapter.poll(get_cursor, force_flush=force_flush):
                    emitted = emitted or bool(batch.events)
                    yield batch
                # stamped only after a SETTLED poll (taken BEFORE it: a change during it is seen next time). A poll that
                # emitted (a run ended, maybe by a liveness blip the S2 rule heals on the next poll) or failed is not
                # (review L2, L3): the next idle poll reads the child in full again
                if stamp is not None and not adapter.live_run_ids and not emitted and _error_count(adapter) == errors:
                    self._stamps[key] = stamp
        for key, adapter in sorted(self._gone.items()):
            yield from adapter.poll(get_cursor, force_flush=force_flush)
            if not adapter.live_run_ids:
                del self._gone[key]  # every run it saw live has ended: nothing is left to watch


# --- the usage ledger (numbers only) --------------------------------------------------------------------------------------
LEDGER_SOURCE = "claude.usage-ledger"
LEDGER_VERSION = "1.0.0"
LEDGER_DIR = "usage-ledger"
MAX_LEDGER_BYTES = 4 * 1024 * 1024
MAX_LEDGER_FILES = 400  # dated files per org folder looked at (the newest by name)
MAX_LINE_BYTES = 64 * 1024
MAX_MODELS = 64
# the numeric fields kept per model entry, as (ledger field, stored field) pairs; every other field is never read.
# (Pairs, not a dict literal: a "...Tokens": "..." pair reads like a key and its value to the public copy's scan.)
MODEL_FIELDS = dict([("inputTokens", "input"), ("outputTokens", "output"), ("cacheReadTokens", "cache_read"),
                     ("cacheWriteTokens", "cache_write"), ("cacheWrite5mTokens", "cache_write_5m"),
                     ("cacheWrite1hTokens", "cache_write_1h"), ("webSearchRequests", "web_search")])
KNOWN_LINE_FIELDS = frozenset({"v", "ts", "models", "isError", "origin", "surface", "sessionId", "tools"})
KNOWN_MODEL_FIELDS = frozenset(MODEL_FIELDS) | {"cost"}
# a model entry's `cost.usd` counts as REPORTED only when its `cost.basis` (compared in memory, never stored or logged) is
# one of these words; anything else (an estimate, an unknown word) is not used and is counted
REPORTED_BASES = frozenset({"reported", "actual", "billed", "invoice", "invoiced", "provider"})
LEDGER_FORMAT = 1  # the ledger's own `v`; another value is still read (numbers only) and counted


@dataclass
class LedgerStats:
    polls: int = 0
    files_seen: int = 0
    files_read: int = 0
    unchanged_files: int = 0
    skipped_large: int = 0
    hardlinked: int = 0
    read_errors: int = 0
    scope_violations: int = 0
    lines: int = 0
    malformed_lines: int = 0
    oversized_lines: int = 0
    bad_lines: int = 0  # valid JSON without a usable ts or models object
    bad_numbers: int = 0  # a model entry with a missing or invalid count: the whole line is skipped
    other_version: int = 0
    dropped_fields: int = 0
    reported_cost_lines: int = 0
    cost_basis_other: int = 0  # a cost object whose basis is not a reported one: its amount is not used
    events: int = 0
    errors: Counter = field(default_factory=Counter)

    def as_counts(self, _sanitizer=None) -> dict[str, int]:
        out = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        out.update({f"errors.{k}": v for k, v in sorted(self.errors.items())})
        return out


@dataclass
class Batch:
    events: list
    cursor: object = None


def _count(value) -> int | None:
    return value if type(value) is int and 0 <= value <= schema.MAX_COUNT else None


def parse_line(rec, stats: LedgerStats) -> tuple[str, dict] | None:
    """(ts, usage.reported data without billing) from one parsed ledger line, or None (counted). Only numbers are read:
    the model names are dict keys that are counted, never kept; strings (origin, surface, sessionId, tool names) are
    never read at all."""
    if not isinstance(rec, dict):
        stats.malformed_lines += 1
        return None
    stats.dropped_fields += sum(1 for key in rec if key not in KNOWN_LINE_FIELDS)
    if rec.get("v") != LEDGER_FORMAT:
        stats.other_version += 1
    ts = ms_to_ts(rec.get("ts"))
    models = rec.get("models")
    if ts is None or not isinstance(models, dict) or not 0 < len(models) <= MAX_MODELS:
        stats.bad_lines += 1
        return None
    totals = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cache_write_1h": 0, "web_search": 0}
    cost = 0.0
    costed = 0
    for entry in models.values():
        if not isinstance(entry, dict):
            stats.bad_numbers += 1
            return None
        stats.dropped_fields += sum(1 for key in entry if key not in KNOWN_MODEL_FIELDS)
        values = {stored: _count(entry.get(name)) for name, stored in MODEL_FIELDS.items()}
        if any(values[k] is None for k in ("input", "output", "cache_read")):
            stats.bad_numbers += 1
            return None
        write = values["cache_write"]
        if write is None:  # the total is absent: the two cache lifetimes add up to it
            if values["cache_write_5m"] is None and values["cache_write_1h"] is None:
                stats.bad_numbers += 1
                return None
            write = (values["cache_write_5m"] or 0) + (values["cache_write_1h"] or 0)
        one_hour = values["cache_write_1h"] or 0
        if one_hour > write:
            one_hour = 0  # not a share of the total: not kept
        for key, value in (("input", values["input"]), ("output", values["output"]),
                           ("cache_read", values["cache_read"]), ("cache_write", write), ("cache_write_1h", one_hour),
                           ("web_search", values["web_search"] or 0)):
            totals[key] += value
        usd = _reported_usd(entry.get("cost"), stats)
        if usd is not None:
            cost += usd
            costed += 1
    if any(v > schema.MAX_COUNT for v in totals.values()):
        stats.bad_numbers += 1
        return None
    data = {k: v for k, v in totals.items() if v or k in ("input", "output", "cache_read", "cache_write")}
    data["models"] = len(models)
    if type(rec.get("isError")) is bool:
        data["error"] = rec["isError"]
    if costed == len(models) and 0 <= cost <= 10 ** 9:  # every model on the line has a reported amount: a whole line
        data["cost_usd"] = round(cost, 6)
        data["cost_basis"] = "reported"
        stats.reported_cost_lines += 1
    else:
        data["cost_basis"] = "unknown"
    return ts, data


def _reported_usd(raw, stats: LedgerStats) -> float | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        stats.cost_basis_other += 1
        return None
    usd, basis = raw.get("usd"), raw.get("basis")
    if not isinstance(basis, str) or basis.casefold() not in REPORTED_BASES:
        stats.cost_basis_other += 1
        return None
    if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or not 0 <= usd <= 10 ** 9:
        stats.cost_basis_other += 1
        return None
    return float(usd)


class UsageLedgerAdapter:
    """The usage ledger of every org folder under Claude-3p\\local-agent-mode-sessions: one usage.reported event per line
    (numbers only), on a per-ledger pseudo run the projections ignore. Polled slowly (the collector's cadence, ~30 s).

    Each file has a byte-offset cursor, stored with its events (like a transcript's): only complete lines past it are read,
    so a restart reads nothing twice and a wipe stays wiped (cursors survive a wipe). A rewrite (a new file index, a
    shorter file, or other first bytes) starts again from 0; ids are deterministic, so that adds nothing either. Every open
    is open, read, close (DELETE shared, links refused, the folder chain re-checked); a file over MAX_LEDGER_BYTES is
    skipped (counted)."""

    def __init__(self, watch: RootWatch, salt: Salt, *, clock=utc_now, billing: str = "api",
                 max_bytes: int = MAX_LEDGER_BYTES):
        self.watch = watch
        self.salt = salt
        self.clock = clock
        self.billing = billing  # the default at ingest; readers apply prices.billing_for(kind) (settings win)
        self.max_bytes = max_bytes
        self.stats = LedgerStats()
        self.sanitizer = None
        self._seen: dict[str, tuple] = {}  # rel -> (size, mtime_ns, dev, ino) after a pass whose batch was stored

    def forget_emitted(self, *_args) -> None:
        """After a wipe or a failed poll: look at every file again (the cursors decide what is new)."""
        self._seen.clear()

    def ledger_key(self, org_rel: str) -> str:
        return self.salt.cursor_id(f"{LEDGER_SOURCE}:{org_rel}")  # a key that never rotates, like a cursor id

    def run_id(self, org_rel: str) -> str:
        return schema.make_run_id(AGENT_KIND, f"usage-ledger:{self.ledger_key(org_rel)}")

    def discover(self) -> list[tuple[str, Path, tuple]]:
        found = []
        for org in self.watch.orgs():
            folder = org.path / LEDGER_DIR
            if not chain_ok(org.chain) or not _real_dir(folder):
                continue
            names = [e for e in _entries(folder) if LEDGER_NAME_RX.fullmatch(e.name)]
            for entry in names[-MAX_LEDGER_FILES:]:  # the newest dates (the names sort by date)
                rel = f"{org.rel}/{LEDGER_DIR}/{entry.name}"
                if LEDGER_RX.fullmatch(rel):
                    found.append((rel, Path(entry.path), (*org.chain, folder)))
        return found

    def poll(self, get_cursor=None, *, force_flush: bool = False):
        self.stats.polls += 1
        get_cursor = get_cursor or (lambda _cursor_id: None)
        try:
            listing = self.discover()
        except Exception as error:
            self.stats.errors[type(error).__name__] += 1
            log.warning("ledger listing error: %s", type(error).__name__)
            return
        live = {rel for rel, _, _ in listing}
        for rel in [r for r in self._seen if r not in live]:
            del self._seen[rel]
        for rel, path, chain in listing:
            self.stats.files_seen += 1
            try:
                batch, stamp = self._read(rel, path, chain, get_cursor)
            except Exception as error:  # one file never stops the others; the TYPE only
                self.stats.errors[type(error).__name__] += 1
                log.warning("ledger error: %s", type(error).__name__)
                continue
            if batch is not None:
                yield batch
            if stamp is not None:  # reached only when the consumer stored the batch and asked for more
                self._seen[rel] = stamp

    def _read(self, rel: str, path: Path, chain, get_cursor):
        """(Batch or None, the stamp to remember or None)."""
        if not LEDGER_RX.fullmatch(rel) or not chain_ok(chain):
            self.stats.scope_violations += 1
            return None, None
        try:
            before = _fileio.lstat_file(path)
        except FileNotFoundError:
            return None, None
        except OSError:
            self.stats.read_errors += 1
            return None, None
        stamp = (before.st_size, before.st_mtime_ns, before.st_dev, before.st_ino)
        if self._seen.get(rel) == stamp:
            self.stats.unchanged_files += 1
            return None, None
        if before.st_nlink > 1:
            self.stats.hardlinked += 1
            return None, stamp
        if before.st_size > self.max_bytes:
            self.stats.skipped_large += 1
            return None, stamp
        key = self.ledger_key(rel.rsplit("/", 2)[0])
        cursor_id = self.salt.cursor_id(f"{LEDGER_SOURCE}:{rel}")
        cur = get_cursor(cursor_id)
        index = f"{before.st_dev}:{before.st_ino}"
        if cur is not None and cur.file_index == index and cur.size == before.st_size \
                and cur.mtime_ns == before.st_mtime_ns:
            self.stats.unchanged_files += 1
            return None, stamp
        try:
            with _fileio.open_shared_read(path) as handle:
                opened = os.fstat(handle.fileno())
                if f"{opened.st_dev}:{opened.st_ino}" != index:
                    raise PermissionError("the file changed while it was being opened")
                raw = handle.read(self.max_bytes + 1)
        except FileNotFoundError:
            return None, None
        except OSError:
            self.stats.read_errors += 1
            return None, None
        if len(raw) > self.max_bytes:
            self.stats.skipped_large += 1
            return None, None
        self.stats.files_read += 1
        offset = 0
        if cur is not None and cur.file_index == index and len(raw) >= cur.offset \
                and head_hash(raw[:cur.head_len]) == cur.head_hash:
            offset = cur.offset
        end = raw.rfind(b"\n") + 1  # complete lines only: a half-written last line waits for the next read
        if end < offset:
            end = offset
        lines = raw[offset:end].split(b"\n")
        head = raw[:min(HEAD_BYTES, end)]
        del raw
        run_id = schema.make_run_id(AGENT_KIND, f"usage-ledger:{key}")
        now = to_ts(self.clock())
        out = []
        for line in lines:
            line = line.rstrip(b"\r")
            if not line.strip():
                continue
            self.stats.lines += 1
            if len(line) > MAX_LINE_BYTES:
                self.stats.oversized_lines += 1
                continue
            try:
                rec = json.loads(line, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                self.stats.malformed_lines += 1
                continue
            parsed = parse_line(rec, self.stats)
            del rec
            if parsed is None:
                continue
            ts, data = parsed
            data["billing"] = self.billing
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
            out.append(schema.build_event(
                "usage.reported", agent_kind=AGENT_KIND, native_key=f"{key}:{ts}:{digest}", ts=ts, observed_ts=now,
                run_id=run_id, data=data, source_kind=LEDGER_SOURCE, adapter_version=LEDGER_VERSION,
                attribution="record", cursor=key, redaction_version=REDACTION_VERSION))
        self.stats.events += len(out)
        cursor = Cursor(cursor_id, LEDGER_SOURCE, index, before.st_size, before.st_mtime_ns, head_hash(head), len(head),
                        end, {})
        return Batch(out, cursor), stamp


def _reject_constant(_name):
    raise ValueError("non-finite number")


# --- what the collector reports about this source (Settings -> Agents data) ---------------------------------------------
def source_status(watch: RootWatch | None) -> dict:
    """{"watched", "present", "sessions", "skipped"}: numbers only (the health snapshot holds no words). watched 0: no
    Claude-3p path (no LOCALAPPDATA); present 0: its agent-mode folder was not found at the last rescan."""
    if watch is None:
        return {"watched": 0, "present": 0, "sessions": 0, "skipped": 0}
    stats = watch.stats
    return {"watched": 1, "present": stats.present, "sessions": stats.roots, "skipped": stats.roots_skipped}
