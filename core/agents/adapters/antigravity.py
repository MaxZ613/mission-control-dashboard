"""Google Antigravity adapter: ~/.gemini/antigravity -> normalised, metadata-only events (adapter version 1).

What it opens (ONLY this; every open goes through scope_kind(), and the read-scope tests instrument open, Path.open, os.open
and sqlite3.connect):
    brain/<id>/.system_generated/logs/transcript.jsonl     one step per line          (AntigravityTranscriptAdapter)
    brain/<id>/.system_generated/subagents/<id>.json       a child conversation's descriptor   (same adapter)
    conversation_summaries.db (+ its -wal)                  the run index, copied to a private temp folder and
                                                            queried there (named columns only); -shm never opened
                                                                                       (AntigravitySummariesAdapter)
It never opens transcript_full.jsonl, logs/chunks/, daemon/ (the hub files hold a CSRF token), conversations/*.db,
messages/, steps/*/output.txt, presence/, config/, scratch/, antigravity_state.pbtxt, the FTS tables or
conversation_parents, and never a path it read from agent data (workspaceUris and friends): A3b reads the workspace URI
only to HASH it as the run's project (decoded and folded in memory like a Claude cwd, core/agents/projects.py); it is never
opened, listed, stored or logged. It lists only brain/ and each
conversation's subagents/ folder; .system_generated/ and logs/ are never listed (logs/ is where chunks/ lives). Links and
junctions are refused, for the files and for the folders on the way to them (brain/ itself included).

What it keeps: per step only step_index, source, type, status, created_at, input_tokens, cache_read_tokens, output_tokens and
the NAMES in tool_calls[].name (as salted hashes: Antigravity's tool names are not a closed list we know). content,
thinking, tool_calls[].args, error, media and everything else is dropped in memory and counted. From a subagent file only
conversationId, spawnStepIndex, state, subagentDescriptor.typeName (hashed) and workspaceUris (A3b: reduced at once to the
salted project hash); from the DB only these named columns (SUMMARY_COLUMNS; never SELECT *): conversation_id,
last_modified_time, status, parent_conversation_id, nesting_depth, not_fully_idle, killed, workspace_uris (A3b: reduced at
once to the salted project hash, the raw value dropped) and project_id (A3d: reduced at once to a salted hash kept in memory
for the worktree fold below, never stored or logged), plus title ONLY while the user's titles opt-in is on (a run.title
event; never preview, agent_name, raw_summary, ...). Logs carry exception TYPES and counts only.

A3d, the worktree fold: a conversation whose workspace is inside Antigravity's own worktrees folder
(~/.gemini/antigravity/worktrees/<id>/<name>) never gets that folder's hash as its project. Its project is the one real
project that its project_id maps to among the conversations whose workspace is NOT a worktree (built in memory from the
rows of the same read), when that mapping is unique; otherwise it has no project (never a wrong one). The worktree's <name>
is never used. A subagent file whose workspace is such a worktree gives no project (its DB row decides).

Events (native keys in brackets; conv = the conversation id, step = step_index):
    run.started  [run id]               the first step, or a DB row whose transcript was never read (after a grace period)
    usage        [conv:step]            a PLANNER_RESPONSE or CHECKPOINT step with tokens. A CHECKPOINT is its own model call
                                        (the shape probe: its tokens never equal a planner step's, are never cumulative and
                                        are context-sized), so it is counted once, as its own request. A re-read, a rewrite
                                        or a repeated step_index adds nothing (same key). Chunk copies are never read.
    tool.started [conv:step:i]          one per tool call name
    usage        [conv:step:i:image]    A8: one billed image per generate_image call in a step whose status is DONE (the
                                        tool NAME and the step status only; never the args, the prompt or the image name).
                                        Model imagen-3.0-generate-002 (fixed on Google's side, the user 2026-11-17), zero
                                        tokens, images 1; a failed step (ERROR: a 429 or a bad prompt) costs nothing, and a
                                        RUNNING line counts nothing until the same step is seen DONE (same key: once).
    error        [conv:step]            an ERROR_MESSAGE step or a step with status ERROR (kind only, never the text)
    run.status   [run:ts:status:]       observations: a RUNNING step -> working; the last step DONE plus the DB's IDLE -> idle
    run.ended    [run:killed]           DB killed = 1, or a subagent file in state KILLED -> outcome cancelled
The model is not in any file this adapter may open (only in protobuf blobs and antigravity_state.pbtxt, which it never
reads), so usage carries model "other" and prices as unknown. output_tokens already include thinking (shape probe), so
`thinking` is never set. There is no waiting-for-approval signal in the files: none is invented. A run that ends in an error
gets an `error` event; its outcome stays unknown (the files never state a failure).

Tailing reuses A1's reader (ClaudeTranscriptAdapter._read_window): byte offsets, b"\\n"-only splitting, a held-back partial
last line, a line cap (skipped by streaming, counted), rewrite detection (file index, size, first-4-KB hash), open, read to
the end, close on every poll with a handle that shares DELETE, and the cursor committed in the same batch as its events.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import shutil
import stat
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import projects, schema
from ..cursor import Cursor, head_hash
from ..prices import DEFAULT_BILLING
from ..redact import VERSION as REDACTION_VERSION
from ..salt import Salt
from ..sanitize import Sanitizer
from ..store import MAX_TS, MIN_TS, to_ts, utc_now
from . import _fileio
from .claude_transcript import ClaudeTranscriptAdapter, _tail_due, window_size

log = logging.getLogger("core.agents.adapters.antigravity")

AGENT_KIND = "antigravity"
SOURCE_TRANSCRIPT = "antigravity.transcript"
SOURCE_SUMMARIES = "antigravity.summaries"
ADAPTER_VERSION = "1.3.0"  # 1.1.0 (A3b): the project hash from the workspace URI, the opt-in DB title; 1.2.0 (A8): images
# 1.3.0 (5.2 FX4): a transcript read window that stops short of the file's end saves the offset it reached as the
#   cursor's size (claude_transcript.window_size), and a cursor stored before with its offset short of its size is read
#   on from its offset once per process (claude_transcript._tail_due): a pass cut short never leaves the rest unread
BILLING = DEFAULT_BILLING[AGENT_KIND]  # the default at ingest; readers apply prices.billing_for(kind) (settings win)

# --- read scope --------------------------------------------------------------------------------------------------------
_ID = r"[A-Za-z0-9_-]{1,64}"
ID_RX = re.compile(_ID)  # fullmatch: a conversation id (folder name, subagent file stem, DB conversation_id)
SCOPE = {
    "transcript": re.compile(rf"brain/{_ID}/\.system_generated/logs/transcript\.jsonl"),
    "subagent": re.compile(rf"brain/{_ID}/\.system_generated/subagents/{_ID}\.json"),
    "summaries": re.compile(r"conversation_summaries\.db"),
}
_SUBAGENT_FILE_RX = re.compile(rf"({_ID})\.json")
SUMMARIES_DB = "conversation_summaries.db"
SUMMARIES_WAL = SUMMARIES_DB + "-wal"  # SQLite's own side file: part of the DB's content, copied with it (never -shm)
SUMMARIES_JOURNAL = SUMMARIES_DB + "-journal"  # only checked for existence (lstat), never opened


def scope_kind(rel: str) -> str | None:
    """"transcript" | "subagent" | "summaries" if the posix path relative to the antigravity folder may be opened."""
    for kind, pattern in SCOPE.items():
        if isinstance(rel, str) and pattern.fullmatch(rel):
            return kind
    return None


def transcript_rel(conv: str) -> str:
    return f"brain/{conv}/.system_generated/logs/transcript.jsonl"


# --- allowlists and closed value sets ---------------------------------------------------------------------------------------
ALLOWED_STEP = {"step_index", "source", "type", "status", "created_at", "input_tokens", "cache_read_tokens", "output_tokens",
                "tool_calls"}
KNOWN_DROPPED_STEP = {"content", "thinking", "error", "media", "truncated_fields"}  # dropped, counted, but not drift
STEP_SOURCES = frozenset({"MODEL", "USER_EXPLICIT", "SYSTEM"})
STEP_TYPES = frozenset({"PLANNER_RESPONSE", "GENERIC", "USER_INPUT", "SYSTEM_MESSAGE", "CHECKPOINT", "ERROR_MESSAGE"})
STEP_STATUSES = frozenset({"DONE", "RUNNING", "ERROR", "INVALID"})
USAGE_TYPES = frozenset({"PLANNER_RESPONSE", "CHECKPOINT"})
TOKEN_KEYS = (("input", "input_tokens"), ("cache_read", "cache_read_tokens"), ("output", "output_tokens"))
ALLOWED_SUBAGENT = {"conversationId", "spawnStepIndex", "state", "subagentDescriptor", "workspaceUris"}
KNOWN_DROPPED_SUBAGENT: set = set()
SUBAGENT_STATES = frozenset({"SUBAGENT_STATE_ALIVE", "SUBAGENT_STATE_KILLED"})
SUMMARY_COLUMNS = ("conversation_id", "last_modified_time", "status", "parent_conversation_id", "nesting_depth",
                   "not_fully_idle", "killed", "workspace_uris",
                   "project_id")  # the ONLY columns ever selected (plus TITLE_COLUMN, opted in); A3d: project_id
TITLE_COLUMN = "title"  # selected only while the user's titles opt-in is on (A3b)
KNOWN_COLUMNS = frozenset(SUMMARY_COLUMNS) | {
    "title", "preview", "step_count", "workspace_uris", "source", "project_id", "agent_name", "battle_id",
    "winning_conversation_id", "last_user_input_time", "last_user_input_step_index", "app_data_dir", "raw_summary",
    "group_id"}  # names seen by the shape probe: only used to count drift, never selected
SUMMARY_IDLE = "CASCADE_RUN_STATUS_IDLE"
SUMMARY_STATUSES = frozenset({SUMMARY_IDLE})
UNKNOWN_NAME_RX = re.compile(r"[A-Z][A-Z0-9_]{0,40}")  # an enum-shaped step type name may be counted by name (dry run only)
MAX_TOOL_CALLS = 200
MAX_SUBAGENT_BYTES = 64 * 1024
MAX_ROWS = 100_000
MAX_DB_BYTES = 256 * 1024 * 1024  # the DB and its -wal together (the real one is ~11 MB)
# A8 (security review H1): the copy is hostile input to SQLite. Only a plain table is read (no view, virtual table or
# generated column: a view over an endless recursive query never yields the row LIMIT counts, and wedged the one writer
# thread), every value is capped, and every statement has a wall-clock deadline.
DB_QUERY_DEADLINE_S = 5.0  # the floor: quick_check plus the SELECT of the real ~11 MB file take well under a second
DB_DEADLINE_BYTES_PER_S = 16 * 1024 * 1024  # (fix round) plus 1 s per 16 MB of copy, so a big but legitimate file (the
# cap, 256 MB, gets 21 s; quick_check reads it at tens of MB/s) is never interrupted on every poll and silently shows no
# summaries. A hostile file can hold the poll at most that long, and at most once per change (COPY_MIN_INTERVAL_S).
DB_MAX_VALUE_BYTES = 1024 * 1024  # SQLITE_LIMIT_LENGTH: no string or blob past this (a summary is a few KB)
DB_PROGRESS_STEPS = 1000  # the deadline is checked every this many SQLite VM steps
VIRTUAL_RX = re.compile(r"\s*CREATE\s+VIRTUAL\b", re.I)
COPY_PREFIX = "mc-antigravity-db-"
COPY_MIN_INTERVAL_S = 30.0  # while the files keep changing, at most one copy per 30 s (the DB poll is every 10 s)
MAX_DEPTH = 32
INVOKE_SUBAGENT = "invoke_subagent"  # the one tool whose call args are read at all: Model and TypeName only, never Role
GENERATE_IMAGE = "generate_image"  # A8: a successful call is one billed image (its args are never read)
IMAGE_MODEL = "imagen-3.0-generate-002"  # A8: the image-generator's model, fixed on Google's side (the user, 2026-11-17)
MAX_SPAWN_STEPS = 512  # per parent transcript, the steps whose invoke_subagent calls are remembered (in its cursor)
MAX_SPAWNS_PER_STEP = 32
DB_ONLY_GRACE_S = 60.0  # a DB row's own run.started waits this long for the transcript reader (which has the real start)
# A run with no new step for this long gets a "quiet" run.ended (outcome unknown), so finished conversations leave the live
# board (A6 review S1). A last step still RUNNING (the IDE crashed or was killed mid-step) gets longer, since one step can
# legitimately run for a while. A newer observation reopens the run (the projection orders observations by time).
QUIET_S = 30 * 60
QUIET_RUNNING_S = 2 * 3600
_TS_RX = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?(Z|[+-]\d{2}:\d{2})")


def parse_seconds(raw) -> str | None:
    """An ISO-like time with a zone (the transcript's 'Z' or the DB's '+00:00', any fraction) as a normalised ts at SECOND
    precision (Antigravity's own precision), else None."""
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    match = _TS_RX.fullmatch(raw)
    if not match:
        return None
    y, mo, d, h, mi, s, zone = match.groups()
    try:
        tz = timezone.utc if zone == "Z" else timezone(
            (1 if zone[0] == "+" else -1) * timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6])))
        ts = to_ts(datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), tzinfo=tz))
    except (ValueError, OverflowError):
        return None
    return ts if MIN_TS <= ts <= MAX_TS else None


def run_id_of(conv: str) -> str:
    return schema.make_run_id(AGENT_KIND, conv)


def _reject_constant(_name):
    raise ValueError("non-finite number")


def _real_dir(path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not _fileio.is_link(st)


def _entries(path) -> list:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError:
        return []


def ag_worktree(path) -> bool:
    """A3d: True for a folder inside Antigravity's own worktrees folder: .gemini/antigravity/worktrees/<id>/... (any case,
    either separator). Pure string work: nothing is opened."""
    if not isinstance(path, str):
        return False
    parts = [p.casefold() for p in re.split(r"[\\/]+", path) if p]
    return any(parts[i:i + 3] == [".gemini", "antigravity", "worktrees"] and len(parts) > i + 3
               for i in range(len(parts)))


def fold_worktrees(rows: list[dict], stats: "Stats | None" = None) -> None:
    """A3d: in place, for the rows of one read: a worktree row's `project` becomes the one real project its project_id
    hash maps to among the non-worktree rows, or stays None (no mapping, or more than one). Drops `_pid` and `_worktree`."""
    real: dict[str, set] = {}
    for row in rows:
        if not row.get("_worktree") and row.get("_pid") and row.get("project"):
            real.setdefault(row["_pid"], set()).add(row["project"])
    for row in rows:
        pid = row.pop("_pid", None)
        if row.pop("_worktree", False):
            found = real.get(pid, set()) if pid else set()
            row["project"] = next(iter(found)) if len(found) == 1 else None
            if stats is not None:
                if row["project"] is None:
                    stats.ag_worktree_unmapped += 1
                else:
                    stats.ag_worktree_folded += 1


def _family_root(parents: dict, conv: str) -> str:
    """Walk parent links to the top (bounded, cycle-safe)."""
    node, seen = conv, {conv}
    for _ in range(MAX_DEPTH):
        parent = parents.get(node)
        if parent is None or parent in seen:
            break
        seen.add(parent)
        node = parent
    return node


@dataclass
class Stats:
    """Counts only. No key is taken from the data, except `unknown_types`: a step type name kept only if it is enum-shaped
    (UNKNOWN_NAME_RX), else "unnamed"; printed by the dry run, never in the collector's health or logs."""
    source_absent: int = 0
    conversations: int = 0
    files_seen: int = 0
    files_read: int = 0
    unchanged_files: int = 0
    lines: int = 0
    malformed_lines: int = 0
    oversized_lines: int = 0
    steps: Counter = field(default_factory=Counter)  # by known step type, plus "unknown"
    unknown_types: Counter = field(default_factory=Counter)
    dropped_fields: int = 0
    unknown_fields: int = 0
    events: Counter = field(default_factory=Counter)
    cursor_resets: int = 0
    read_errors: int = 0
    scope_violations: int = 0
    record_errors: Counter = field(default_factory=Counter)
    bad_ts: int = 0
    no_native_key: int = 0
    usage_unreadable: int = 0
    tokens_on_other_types: int = 0
    model_unreported: int = 0
    images: Counter = field(default_factory=Counter)  # A8: generate_image calls seen, by step status (done, error, ...)
    subagent_files: int = 0
    subagent_links: int = 0
    subagent_errors: int = 0
    # summaries DB
    db_absent: int = 0
    db_polls: int = 0
    db_rows: int = 0
    db_busy: int = 0
    db_errors: Counter = field(default_factory=Counter)
    db_no_table: int = 0
    db_refused: int = 0  # A8 (H1): the summaries object is not a plain table (a view, a virtual table, generated columns)
    db_timeouts: int = 0  # A8 (H1): a statement passed DB_QUERY_DEADLINE_S and was interrupted
    db_too_large: int = 0
    db_torn: int = 0
    db_deferred: int = 0
    copy_cleanup_failed: int = 0
    copies_swept: int = 0
    usage_changed: int = 0
    quiet_ends: int = 0
    spawn_calls: int = 0  # invoke_subagent calls read (their Model and TypeName only)
    tier_matched: int = 0  # gauges, set on every poll: subagents whose parent's call states a tier, and why not
    tier_absent: int = 0
    tier_unmatched: int = 0
    tier_ambiguous: int = 0
    db_copies: int = 0
    db_missing_columns: int = 0
    db_extra_columns: int = 0
    db_bad_rows: int = 0
    not_fully_idle: int = 0
    idle_without_transcript: int = 0
    idle_last_step_not_done: int = 0
    project_unusable: int = 0  # A3b: a workspace URI that was present but not a usable file:// path (no project)
    project_folded: int = 0  # A3b: a workspace inside a side-session worktree, hashed as its project root
    ag_worktree: int = 0  # A3d: a workspace inside Antigravity's own worktrees folder (no project of its own)
    ag_worktree_folded: int = 0  # A3d: ... given its project_id's unique real project
    ag_worktree_unmapped: int = 0  # A3d: ... whose project_id maps to no real project, or to more than one
    titles_kept: int = 0  # A3b: run.title events built (titles opt-in on)

    def as_counts(self, sanitizer: Sanitizer | None = None) -> dict[str, int]:
        out = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        for name in ("steps", "events", "record_errors", "db_errors", "unknown_types", "images"):
            out.update({f"{name}.{k}": v for k, v in sorted(getattr(self, name).items())})
        if sanitizer is not None:
            out["other_values"] = sanitizer.other
            out.update({f"other_by_field.{k}": v for k, v in sorted(sanitizer.other_by_field.items())})
            out["redaction_hits"] = sanitizer.hits
            out["invalid_numbers"] = sanitizer.invalid_numbers
        return out


@dataclass(frozen=True)
class Source:
    rel: str
    path: Path
    conv: str


@dataclass
class Batch:
    events: list
    cursor: Cursor | None


class _FileState:
    """A transcript cursor's `extra`: reduced values only (a flag, enums, timestamps, a step index), never agent text.
    The summaries adapter reads last_status / last_ts from it (the last step DONE + the DB's IDLE -> idle)."""

    def __init__(self, started=False, skipping=False, last_status=None, last_ts=None, last_index=None, first_ts=None,
                 spawns=None):
        self.spawns = _clean_spawns(spawns)  # {step: {call index: [subagent_type, model_tier, ts]}}, enums and ts only
        self.started = bool(started)
        self.first_ts = first_ts if isinstance(first_ts, str) and schema.TS_RX.fullmatch(first_ts) else None
        self.skipping = bool(skipping)
        self.last_status = last_status if last_status in STEP_STATUSES else None
        self.last_ts = last_ts if isinstance(last_ts, str) and schema.TS_RX.fullmatch(last_ts) else None
        self.last_index = last_index if type(last_index) is int else None

    def reset(self) -> None:
        self.__init__()

    @classmethod
    def from_extra(cls, extra: dict) -> "_FileState":
        return cls(extra.get("started"), extra.get("skipping"), extra.get("last_status"), extra.get("last_ts"),
                   extra.get("last_index"), extra.get("first_ts"), extra.get("spawns"))

    def to_extra(self) -> dict:
        return {"started": self.started, "skipping": self.skipping, "last_status": self.last_status,
                "last_ts": self.last_ts, "last_index": self.last_index, "first_ts": self.first_ts,
                **({"spawns": self.spawns} if self.spawns else {})}


def _clean_spawns(raw) -> dict:
    """A cursor's remembered invoke_subagent calls, re-validated on load: enums, a ts and small ints only."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for step, calls in list(raw.items())[:MAX_SPAWN_STEPS]:
        if not (isinstance(step, str) and step.isdigit() and len(step) <= 10 and isinstance(calls, dict)):
            continue
        kept = {}
        for i, call in list(calls.items())[:MAX_SPAWNS_PER_STEP]:
            if isinstance(i, str) and i.isdigit() and len(i) <= 4 and isinstance(call, list) and len(call) == 3 \
                    and call[0] in schema.SUBAGENT_TYPES | {None} and call[1] in schema.MODEL_TIERS | {None} \
                    and isinstance(call[2], str) and schema.TS_RX.fullmatch(call[2]):
                kept[i] = list(call)
        if kept:
            out[step] = kept
    return out


def _json_arg(value):
    """invoke_subagent args are JSON-encoded strings ("\"flash\""); a bare string is taken as it is."""
    if isinstance(value, str) and value.startswith('"'):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, str) else None


@dataclass(frozen=True)
class _Child:
    parent: str
    killed: bool
    agent_type: str | None
    ts: str | None  # the subagent file's mtime: the only time it carries
    spawn_step: int | None = None  # the parent's step whose invoke_subagent call made it (spawnStepIndex)
    subagent_type: str | None = None  # typeName as a closed enum (schema.SUBAGENT_TYPES)
    project: str | None = None  # A3b: the salted project hash of its workspaceUris (the URI itself is dropped)


class _Base:
    def __init__(self, root: Path, salt: Salt, *, clock=utc_now, sanitizer: Sanitizer | None = None,
                 stats: Stats | None = None, titles=None, suggest=None):
        self.root = Path(root)  # the antigravity folder (injectable; tests use a temp tree)
        self.suggest = suggest  # A3c: suggest(project_hash, folder): the collector's in-memory suggestion book, or None
        self.titles = titles or (lambda: False)  # A3b: the user's titles opt-in; OFF by default
        self.salt = salt
        self.clock = clock
        self.sanitizer = sanitizer or Sanitizer(salt)
        self.stats = stats or Stats()
        # The non-cursor parts (subagent ends, DB observations and ends) keep what they already emitted in a STATE cursor,
        # committed with the events and kept by a wipe (like the desktop index, A2 S4): an unchanged source writes nothing,
        # a wipe or a restart does not bring history back, and a failed store (rolled back with its events) re-yields
        # exactly what is missing. {group (a run id): [short event ids derived from it now]}; groups no longer on disk go.
        self._usage_counts: dict[str, tuple] = {}  # usage key -> the counts first seen (a changed repeat is counted)

    def forget_emitted(self, *_args) -> None:
        """After a failed store or a wipe: drop the in-memory caches. What was emitted lives in the state cursor (which
        the store rolled back with a failed batch, and a wipe keeps), so nothing else is needed here."""
        self._usage_counts = {}

    def _present(self) -> bool:
        if _real_dir(self.root):
            return True
        self.stats.source_absent += 1  # not an error: Antigravity is not installed, or not used yet
        return False

    def _project(self, raw) -> str | None:
        """A3b: a workspace URI list -> the salted hash of its first entry's project (decoded, canonical, a side-session
        worktree folded), else None (counted). The value is never opened, stored or logged."""
        if raw is None or raw == "" or raw == []:
            return None
        path = projects.workspace_path(raw)
        if ag_worktree(path):  # A3d: never the worktree's own hash (and no suggestion: its <name> is never used)
            self.stats.ag_worktree += 1
            return None
        key, folded = projects.project_key_info(path)
        if key is None:
            self.stats.project_unusable += 1
            return None
        self.stats.project_folded += folded
        project_hash = self.salt.hash(key)
        if self.suggest is not None:
            self.suggest(project_hash, path)  # A3c: the decoded folder as text, for the in-memory suggestion book only
        return project_hash

    def _build(self, etype, source_kind, conv, parents, key, ts, data, cursor=None, hits=0) -> dict:
        parent = parents.get(conv)
        root = _family_root(parents, conv)
        event = schema.build_event(
            etype, agent_kind=AGENT_KIND, native_key=key, ts=ts, observed_ts=to_ts(self.clock()), run_id=run_id_of(conv),
            data={k: v for k, v in data.items() if v is not None}, source_kind=source_kind, adapter_version=ADAPTER_VERSION,
            attribution="record", parent_run_id=run_id_of(parent) if parent else None,
            root_run_id=run_id_of(root), link="subagent" if parent else None, cursor=cursor,
            redaction_version=REDACTION_VERSION, hits=hits,
            content_level=schema.TITLE_LEVEL if data.get("title") is not None else "none")
        return event

    def _state_batch(self, source: str, get_cursor, groups: dict) -> Batch | None:
        """groups: {group: [events derived from it now]} (None: unchanged, keep what the state has). Returns the batch of
        events not emitted before, with the new state cursor, or None when nothing changed."""
        state_id = self.salt.cursor_id(f"{source}:state")
        cur = get_cursor(state_id)
        old = cur.extra.get("emitted") if cur and isinstance(cur.extra.get("emitted"), dict) else {}
        new, out = {}, []
        for group, events in groups.items():
            if events is None:
                if group in old:
                    new[group] = old[group]
                continue
            had = set(old.get(group) or ())
            # a run.title is never remembered (A3b), so it is yielded whenever its row is rebuilt: turning titles off
            # deletes them from the store, and turning them on again must bring them back (a stored one: a no-op)
            ids = sorted({_emitted_id(e) for e in events if e["type"] != "run.title"})
            if ids:
                new[group] = ids
            out += [e for e in events if _emitted_id(e) not in had]
        for event in out:
            self.stats.events[event["type"]] += 1
        if not out and new == old:
            return None
        return Batch(out, Cursor(state_id, source, "-", 0, 0, "-", 0, 0, {"emitted": new}))


class AntigravityTranscriptAdapter(_Base):
    """brain/<id>/.system_generated/logs/transcript.jsonl and subagents/*.json -> events. poll() like A1's adapter."""

    # A1's tail reader, reused as is (not copied): it needs self._open, self.stats.{cursor_resets, oversized_lines},
    # self.{chunk_size, max_line_bytes, batch_lines, batch_bytes}, src.{rel, path} and state.{skipping, reset()}
    _read_window = ClaudeTranscriptAdapter._read_window

    def __init__(self, root: Path, salt: Salt, *, clock=utc_now, max_line_bytes: int = 8 * 1024 * 1024,
                 chunk_size: int = 1 << 20, batch_lines: int = 2000, batch_bytes: int = 8 * 1024 * 1024, **kw):
        super().__init__(root, salt, clock=clock, **kw)
        self.max_line_bytes = max_line_bytes
        self.chunk_size = chunk_size
        self.batch_lines = batch_lines
        self.batch_bytes = batch_bytes
        self._subagent_cache: dict[str, tuple] = {}  # rel -> ((size, mtime_ns, index), parsed)
        self.children: dict[str, _Child] = {}  # child conversation -> what its parent's subagent file says
        self.conversations: list[str] = []  # the conversation folders found by the last poll
        self._tails_checked: set[str] = set()  # 5.2 FX4: cursor ids read on from once (offset short of the stamped size)

    # --- discovery ---------------------------------------------------------------------------------------------------------
    def _open(self, rel: str, path):
        if scope_kind(rel) is None:  # defence in depth: discovery already guarantees this
            self.stats.scope_violations += 1
            raise PermissionError("outside the read scope")
        _fileio.lstat_file(path)  # refuses links and non-files
        return _fileio.open_shared_read(path)

    def discover(self) -> list[str]:
        """The conversation folders under brain/ (real folders with an id-shaped name), sorted."""
        found = []
        brain = self.root / "brain"
        if not _real_dir(brain):  # a junction or link at brain/ itself is refused like every folder below it (review R2)
            return found
        for entry in _entries(brain):
            if ID_RX.fullmatch(entry.name) and _real_dir(entry.path):
                found.append(entry.name)
        return found

    def _generated(self, conv: str) -> Path | None:
        path = self.root / "brain" / conv / ".system_generated"
        return path if _real_dir(path) else None

    # --- polling -------------------------------------------------------------------------------------------------------------
    def poll(self, get_cursor, *, force_flush: bool = False):
        if not self._present():
            return
        convs = self.discover()
        self.conversations = convs
        self.stats.conversations = len(convs)
        self._load_children(convs)
        parents = {child: c.parent for child, c in self.children.items()}
        for conv in convs:
            generated = self._generated(conv)
            if generated is None or not _real_dir(generated / "logs"):
                continue
            src = Source(transcript_rel(conv), generated / "logs" / "transcript.jsonl", conv)
            try:
                _fileio.lstat_file(src.path)
            except FileNotFoundError:
                continue
            except OSError:
                self.stats.read_errors += 1
                continue
            self.stats.files_seen += 1
            try:
                yield from self._poll_source(src, get_cursor, parents)
            except OSError as error:
                self.stats.read_errors += 1
                log.warning("read error: %s", type(error).__name__)
            except Exception as error:  # a bug must not stop the other files
                self.stats.record_errors[type(error).__name__] += 1
                log.warning("source error: %s", type(error).__name__)
        # last: subagent ends, and the tiers the parents' calls state (the parents' cursors are stored by now)
        groups: dict = {}
        for event in self._child_ends(parents) + self._tier_starts(get_cursor, parents):
            groups.setdefault(event["run_id"], []).append(event)
        batch = self._state_batch(SOURCE_TRANSCRIPT, get_cursor, groups)
        if batch is not None:
            yield batch

    def _poll_source(self, src: Source, get_cursor, parents):
        cursor_id = self.salt.cursor_id(f"{SOURCE_TRANSCRIPT}:{src.rel}")
        cur = get_cursor(cursor_id)
        before = _fileio.lstat_file(src.path)
        index = f"{before.st_dev}:{before.st_ino}"
        state = _FileState.from_extra(cur.extra) if cur else _FileState()
        if (cur is not None and cur.size == before.st_size and cur.mtime_ns == before.st_mtime_ns and cur.file_index == index
                and not _tail_due(cur, cursor_id, self._tails_checked)):
            self.stats.unchanged_files += 1
            return
        self.stats.files_read += 1
        offset = None
        while True:
            window = self._read_window(src, index, state, cur if offset is None else None, offset)
            events = self._process_lines(window.lines, src, state, cursor_id, parents)
            head_len = min(window.committed, len(window.head))
            yield Batch(events, Cursor(cursor_id, SOURCE_TRANSCRIPT, index, window_size(window, before), before.st_mtime_ns,
                                       head_hash(window.head[:head_len]), head_len, window.committed, state.to_extra()))
            if window.eof:
                if window.committed < before.st_size:  # 5.2 FX4: a held-back partial line waits (not read again here)
                    self._tails_checked.add(cursor_id)
                return
            offset = window.committed

    # --- steps ----------------------------------------------------------------------------------------------------------------
    def _process_lines(self, lines, src: Source, state: _FileState, cursor_id: str, parents) -> list:
        events = []
        for raw in lines:
            raw = raw.rstrip(b"\r")
            if not raw.strip():
                continue
            self.stats.lines += 1
            try:
                rec = json.loads(raw, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                self.stats.malformed_lines += 1
                continue
            if not isinstance(rec, dict):
                self.stats.malformed_lines += 1
                continue
            h0 = self.sanitizer.hits
            try:
                built = self._step(rec, src.conv, state)
                hits = self.sanitizer.hits - h0
                for etype, key, ts, data in built:
                    events.append(self._build(etype, SOURCE_TRANSCRIPT, src.conv, parents, key, ts, data, cursor_id, hits))
                    self.stats.events[etype] += 1
            except Exception as error:  # one bad step never stops the file; the TYPE only
                self.stats.record_errors[type(error).__name__] += 1
                log.warning("record error: %s", type(error).__name__)
        return events

    def _step(self, rec: dict, conv: str, state: _FileState) -> list[tuple]:
        """One step -> [(event type, native key, ts, data)]. Only allowlisted keys are read; the rest is counted and dropped."""
        san = self.sanitizer
        for key in rec:
            if key not in ALLOWED_STEP:
                self.stats.dropped_fields += 1
                if key not in KNOWN_DROPPED_STEP:
                    self.stats.unknown_fields += 1
        stype = rec.get("type")
        if isinstance(stype, str) and stype in STEP_TYPES:
            self.stats.steps[stype] += 1
        else:
            self.stats.steps["unknown"] += 1
            named = isinstance(stype, str) and UNKNOWN_NAME_RX.fullmatch(stype)
            self.stats.unknown_types[stype if named else "unnamed"] += 1
            stype = None
        status = san.enum(rec.get("status"), STEP_STATUSES | {schema.OTHER}, "step_status")
        san.enum(rec.get("source"), STEP_SOURCES | {schema.OTHER}, "step_source")  # read for drift only: not stored
        step = san.integer(rec.get("step_index"), 0, 10 ** 9)
        ts = parse_seconds(rec.get("created_at"))
        if ts is None:
            self.stats.bad_ts += 1
            ts = state.last_ts
        if step is None or ts is None:
            self.stats.no_native_key += 1
            return []
        run_id = run_id_of(conv)
        out = []
        if not state.started:
            data = {"session_id": conv.lower() if schema.UUID_RX.fullmatch(conv.lower()) else None, "controllable": []}
            child = self.children.get(conv)
            if child is not None:
                data["agent_type"] = child.agent_type
                data["subagent_type"] = child.subagent_type
                data["project_label"] = child.project
                self.stats.subagent_links += 1
            out.append(("run.started", run_id, ts, data))
            state.started, state.first_ts = True, ts
        if status == "RUNNING":
            out.append(("run.status", f"{run_id}:{ts}:working:", ts, {"status": "working"}))
        key = f"{conv}:{step}"
        tokens = {name: rec.get(src) for name, src in TOKEN_KEYS}
        if any(v is not None for v in tokens.values()):
            if stype in USAGE_TYPES:
                counts = {name: san.integer(v) for name, v in tokens.items()}
                if counts["input"] is None and counts["output"] is None:
                    self.stats.usage_unreadable += 1
                else:
                    self.stats.model_unreported += 1
                    seen = self._usage_counts.setdefault(key, tuple(counts.values()))
                    if seen != tuple(counts.values()):
                        self.stats.usage_changed += 1  # first wins (never a double count); a later, different count is drift
                    out.append(("usage", key, ts, {
                        "model": schema.OTHER, "input": counts["input"] or 0, "output": counts["output"] or 0,
                        "cache_read": counts["cache_read"] or 0, "cache_write": 0,
                        "cost_basis": "unknown", "billing": BILLING}))
            else:
                self.stats.tokens_on_other_types += 1
        calls = rec.get("tool_calls")
        for i, call in enumerate(calls[:MAX_TOOL_CALLS] if isinstance(calls, list) else ()):
            if not isinstance(call, dict):
                continue
            self.stats.dropped_fields += sum(1 for k in call if k != "name")  # args (content) and anything else
            name = call.get("name")
            tool = san.hashed(name) if isinstance(name, str) and name else None  # names are not a known closed list
            if tool is None:
                self.stats.no_native_key += 1
                continue
            tool_key = f"{key}:{i}"
            out.append(("tool.started", tool_key, ts, {"tool_use_id": tool_key, "tool": tool}))
            if name == INVOKE_SUBAGENT:  # the one exception to "args are never read": Model and TypeName, as enums
                self._spawn(state, step, i, call.get("args"), ts)
            elif name == GENERATE_IMAGE:  # A8: the name and the step's status only
                self.stats.images[(status or "none").lower()] += 1
                if status == "DONE":
                    out.append(("usage", f"{tool_key}:image", ts, {
                        "model": IMAGE_MODEL, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "images": 1,
                        "cost_basis": "unknown", "billing": BILLING}))
        if stype == "ERROR_MESSAGE" or status == "ERROR":
            kind = "tool" if stype != "ERROR_MESSAGE" and isinstance(calls, list) and calls else "harness"
            out.append(("error", key, ts, {"kind": kind}))
        if status in STEP_STATUSES:
            state.last_status = status
        state.last_ts = max(state.last_ts or ts, ts)
        state.last_index = step
        return out

    def _spawn(self, state, step: int, i: int, args, ts: str) -> None:
        self.stats.spawn_calls += 1
        if not isinstance(args, dict):
            return
        san = self.sanitizer
        model = _json_arg(args.get("Model"))
        tier = san.enum(model, schema.MODEL_TIERS, "model_tier") if model is not None or "Model" in args else None
        type_name = _json_arg(args.get("TypeName"))
        subagent_type = san.enum(type_name, schema.SUBAGENT_TYPES, "subagent_type") if type_name is not None else None
        calls = state.spawns.get(str(step))
        if calls is None:
            if len(state.spawns) >= MAX_SPAWN_STEPS:
                return
            calls = state.spawns[str(step)] = {}
        if len(calls) < MAX_SPAWNS_PER_STEP or str(i) in calls:
            old = calls.get(str(i))
            # a step line seen again (RUNNING, then DONE) keeps what it stated: a later line only fills what was missing
            calls[str(i)] = [subagent_type or (old[0] if old else None), tier or (old[1] if old else None),
                             old[2] if old else ts]

    def _tier_starts(self, get_cursor, parents: dict) -> list:
        """A run.started (same id as the child's own) carrying the tier the parent's invoke_subagent call states, for each
        subagent whose call is found. Matching: the parent's calls at the child's spawnStepIndex; one tier for all of them
        -> that tier; else the calls with the child's TypeName, if they agree; else ambiguous (counted, no tier)."""
        out, counts = [], Counter()
        states: dict = {}
        for child, info in self.children.items():
            if info.spawn_step is None:
                counts["unmatched"] += 1
                continue
            if info.parent not in states:
                cur = get_cursor(self.salt.cursor_id(f"{SOURCE_TRANSCRIPT}:{transcript_rel(info.parent)}"))
                states[info.parent] = _FileState.from_extra(cur.extra).spawns if cur else {}
            calls = list((states[info.parent].get(str(info.spawn_step)) or {}).values())
            if not calls:
                counts["unmatched"] += 1
                continue
            tiers = {c[1] for c in calls}
            if len(tiers) > 1:
                calls = [c for c in calls if c[0] is not None and c[0] == info.subagent_type]
                tiers = {c[1] for c in calls}
                if len(tiers) != 1:
                    counts["ambiguous"] += 1
                    continue
            tier = tiers.pop()
            if tier is None:
                counts["absent"] += 1  # the call states no Model: the role/default assumption prices it
                continue
            counts["matched"] += 1
            data = {"session_id": child.lower() if schema.UUID_RX.fullmatch(child.lower()) else None, "controllable": [],
                    "subagent_type": info.subagent_type, "model_tier": tier, "project_label": info.project}
            out.append(self._build("run.started", SOURCE_TRANSCRIPT, child, parents, run_id_of(child),
                                   min(c[2] for c in calls), data))
        self.stats.tier_matched, self.stats.tier_absent = counts["matched"], counts["absent"]
        self.stats.tier_unmatched, self.stats.tier_ambiguous = counts["unmatched"], counts["ambiguous"]
        return out

    # --- subagent files -----------------------------------------------------------------------------------------------------
    def _load_children(self, convs: list[str]) -> None:
        children: dict[str, _Child] = {}
        cache: dict[str, tuple] = {}
        for parent in convs:
            generated = self._generated(parent)
            if generated is None or not _real_dir(generated / "subagents"):
                continue
            for entry in _entries(generated / "subagents"):
                match = _SUBAGENT_FILE_RX.fullmatch(entry.name)
                if not match:
                    continue
                rel = f"brain/{parent}/.system_generated/subagents/{entry.name}"
                parsed = self._subagent(rel, Path(entry.path), cache)
                if parsed is None:
                    continue
                child, info = parsed
                if child != parent and child not in children:
                    children[child] = replace(info, parent=parent)
        self._subagent_cache = cache
        # a forged file cannot make a cycle: a link that would close one is dropped
        for child in list(children):
            node, seen = children[child].parent, {child}
            for _ in range(MAX_DEPTH):
                if node in seen:
                    del children[child]
                    break
                seen.add(node)
                node = children[node].parent if node in children else None
                if node is None:
                    break
        self.children = children

    def _subagent(self, rel: str, path: Path, cache: dict):
        try:
            st = _fileio.lstat_file(path)
        except FileNotFoundError:
            return None
        except OSError:
            self.stats.subagent_errors += 1
            return None
        signature = (st.st_size, st.st_mtime_ns, f"{st.st_dev}:{st.st_ino}")
        old = self._subagent_cache.get(rel)
        if old is not None and old[0] == signature:
            cache[rel] = old
            return old[1]
        self.stats.subagent_files += 1
        parsed = None
        try:
            if st.st_size <= MAX_SUBAGENT_BYTES:
                with self._open(rel, path) as handle:
                    doc = json.loads(handle.read(MAX_SUBAGENT_BYTES + 1), parse_constant=_reject_constant)
                parsed = self._subagent_doc(doc, st)
            else:
                self.stats.subagent_errors += 1
        except (OSError, ValueError, RecursionError) as error:
            self.stats.subagent_errors += 1
            log.warning("subagent error: %s", type(error).__name__)
        cache[rel] = (signature, parsed)
        return parsed

    def _subagent_doc(self, doc, st):
        if not isinstance(doc, dict):
            self.stats.subagent_errors += 1
            return None
        san = self.sanitizer
        for key in doc:
            if key not in ALLOWED_SUBAGENT:
                self.stats.dropped_fields += 1
                self.stats.unknown_fields += key not in KNOWN_DROPPED_SUBAGENT
        child = doc.get("conversationId")
        if not isinstance(child, str) or not ID_RX.fullmatch(child):
            self.stats.subagent_errors += 1
            return None
        state = san.enum(doc.get("state"), SUBAGENT_STATES | {schema.OTHER}, "subagent_state")
        spawn = san.integer(doc.get("spawnStepIndex"), 0, 10 ** 9)  # matches the parent's invoke_subagent step
        descriptor = doc.get("subagentDescriptor")
        type_name = subagent_type = None
        if isinstance(descriptor, dict):
            self.stats.dropped_fields += sum(1 for k in descriptor if k != "typeName")  # role: free text, never read
            name = descriptor.get("typeName")
            type_name = san.hashed(name) if isinstance(name, str) and name else None
            subagent_type = san.enum(name, schema.SUBAGENT_TYPES, "subagent_type") if isinstance(name, str) and name \
                else None
        ts = to_ts(datetime.fromtimestamp(st.st_mtime_ns // 10 ** 9, timezone.utc))
        project = self._project(doc.get("workspaceUris"))  # reduced HERE; the URI goes no further
        return child, _Child("", state == "SUBAGENT_STATE_KILLED", type_name, ts if MIN_TS <= ts <= MAX_TS else None,
                             spawn, subagent_type, project)

    def _child_ends(self, parents: dict) -> list:
        events = []
        for child, info in self.children.items():
            if info.killed and info.ts:
                events.append(self._build("run.ended", SOURCE_TRANSCRIPT, child, parents, f"{run_id_of(child)}:killed",
                                          info.ts, {"outcome": "cancelled"}))
        return events


def db_deadline_s(copy: Path) -> float:
    """The wall-clock allowance for every statement on a private copy: the floor plus 1 s per DB_DEADLINE_BYTES_PER_S of the
    copy and its -wal (fix round, review 7). db_timeouts in the collector's health drift counts every interruption."""
    size = 0
    for path in (copy, copy.with_name(copy.name + "-wal")):
        try:
            size += os.stat(path).st_size
        except OSError:
            pass
    return DB_QUERY_DEADLINE_S + size / DB_DEADLINE_BYTES_PER_S


class AntigravitySummariesAdapter(_Base):
    """conversation_summaries.db -> run.started (for rows with no transcript), idle observations, killed ends.

    SQLite never runs on the IDE's own files: even ?mode=ro creates -wal/-shm beside a WAL database and takes locks (A6
    review R1). The DB and its -wal (link-refusing, shared-read opens; never -shm) are copied into a private temp folder,
    checked unchanged across the copy, and queried there with a zero busy timeout, one short SELECT of named columns. A copy
    taken while the IDE wrote, or a busy or locked copy, is "try next poll" (counted). The copy is reused while both files
    are unchanged. Missing, extra or renamed columns are drift (counted); a row is read only
    for the columns that exist. The FTS tables and conversation_parents are never touched: parent_conversation_id and
    nesting_depth on the row are enough for the links."""

    def __init__(self, root: Path, salt: Salt, *, clock=utc_now, grace_s: float = DB_ONLY_GRACE_S,
                 copy_dir: Path | None = None, **kw):
        """copy_dir: where the private DB copies go (the collector passes %LOCALAPPDATA%\\MissionControl\\agents\\tmp,
        hardened and checked private); None means the system temp folder (tests, the dry run). Leftover copies from a
        crash are swept from copy_dir at start."""
        super().__init__(root, salt, clock=clock, **kw)
        self.grace_s = grace_s
        self.copy_dir = Path(copy_dir) if copy_dir is not None else None
        self._copy_at: datetime | None = None
        if self.copy_dir is not None:
            for entry in _entries(self.copy_dir):
                if entry.name.startswith(COPY_PREFIX) and _real_dir(entry.path):  # never follow a link out of the folder
                    self._remove(Path(entry.path))
                    self.stats.copies_swept += 1
        self._seen: dict[str, tuple] = {}  # conv -> what its events were built from last time (unchanged: not rebuilt)
        self._copy_sig: tuple | None = None  # (db, wal) (size, mtime_ns) of the last good copy, and its rows
        self._copy_rows: list[dict] | None = None
        self._titles_on = False  # the opt-in the cached rows were read under (A3b)

    def forget_emitted(self, *_args) -> None:
        super().forget_emitted()
        self._seen = {}
        self._copy_sig = self._copy_rows = None

    def titles_purged(self) -> None:
        """A3b: the collector purged every stored title: rebuild every row on the next poll (the state cursor never
        remembers a run.title), so turning titles on again, even before that poll, brings them back."""
        self.forget_emitted()

    def _sig(self, path: Path) -> tuple | None:
        """(size, mtime_ns) of a regular file, None if absent. A link or a non-file raises PermissionError."""
        try:
            st = _fileio.lstat_file(path)
        except FileNotFoundError:
            return None
        return st.st_size, st.st_mtime_ns

    @staticmethod
    def _head(path: Path, size: int) -> bytes:
        with _fileio.open_shared_read(path) as fh:
            return fh.read(size)

    def _signature(self, db: Path, wal: Path) -> tuple | None:
        """What the copy depends on: both files' (size, mtime) plus a hash of the DB header (its change counter) and the
        WAL header (its salts change on a WAL restart), since (size, mtime) alone misses a same-size write inside one
        clock tick (review S5). None when the DB is absent."""
        sig_db, sig_wal = self._sig(db), self._sig(wal)
        if sig_db is None:
            return None
        heads = self._head(db, 100) + (self._head(wal, 32) if sig_wal else b"")
        return sig_db, sig_wal, hashlib.sha256(heads).hexdigest()

    def _remove(self, folder: Path) -> None:
        shutil.rmtree(folder, ignore_errors=True)
        if os.path.lexists(folder):
            self.stats.copy_cleanup_failed += 1  # swept at the next start

    def _rows(self) -> list[dict] | None:
        titles = bool(self.titles())
        if titles != self._titles_on:  # the opt-in changed: the cached rows were read under the other rule
            self._titles_on = titles
            self._copy_sig = self._copy_rows = None
            self._seen = {}
        if scope_kind(SUMMARIES_DB) != "summaries":  # pragma: no cover - a constant
            self.stats.scope_violations += 1
            return None
        db, wal = self.root / SUMMARIES_DB, self.root / SUMMARIES_WAL
        if os.path.lexists(self.root / SUMMARIES_JOURNAL):
            self.stats.db_busy += 1  # a rollback-mode write is in progress: the DB file may be half-written, try next poll
            return None
        try:
            sig = self._signature(db, wal)  # a link or a folder is refused (either file)
        except FileNotFoundError:
            self.stats.db_busy += 1  # the -wal went away between two looks (a checkpoint): try next poll
            return None
        except OSError:
            self.stats.read_errors += 1
            return None
        if sig is None:
            self.stats.db_absent += 1
            return None
        if sig == self._copy_sig:
            return self._copy_rows  # nothing changed: no copy, no SQLite (rows still re-checked for the grace period)
        now = self.clock()
        if self._copy_rows is not None and self._copy_at is not None \
                and (now - self._copy_at).total_seconds() < COPY_MIN_INTERVAL_S:
            self.stats.db_deferred += 1  # still changing: the last copy's rows for now, a new copy at most every 30 s
            return self._copy_rows
        if sig[0][0] + (sig[1][0] if sig[1] else 0) > MAX_DB_BYTES:
            self.stats.db_too_large += 1
            return None
        folder = Path(tempfile.mkdtemp(prefix=COPY_PREFIX, dir=self.copy_dir))
        try:
            copy = folder / "summaries.db"
            try:
                for source, target in ((db, copy), (wal, folder / "summaries.db-wal")):
                    if source is wal and sig[1] is None:
                        continue
                    with _fileio.open_shared_read(source) as src, open(target, "wb") as dst:
                        dst.write(src.read(MAX_DB_BYTES + 1))
                after = self._signature(db, wal)
            except FileNotFoundError:
                self.stats.db_busy += 1  # the IDE checkpointed or replaced a file during the copy: try next poll
                return None
            except OSError:
                self.stats.read_errors += 1
                return None
            if after != sig:
                self.stats.db_busy += 1  # written during the copy: the copy may be torn, try next poll
                return None
            self.stats.db_copies += 1
            rows = self._query(copy)
            if rows is not None:
                self._copy_sig, self._copy_rows, self._copy_at = sig, rows, now
            return rows
        finally:
            self._remove(folder)

    def _query(self, copy: Path) -> list[dict] | None:
        try:
            conn = sqlite3.connect(str(copy), timeout=0, isolation_level=None)  # the private copy, never the IDE's file
        except sqlite3.Error as error:
            self._db_error(error)
            return None
        allowance = db_deadline_s(copy)
        deadline = time.monotonic() + allowance
        try:
            conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, DB_PROGRESS_STEPS)  # 1: interrupt
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, DB_MAX_VALUE_BYTES)
            conn.execute("PRAGMA trusted_schema = OFF")
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                self.stats.db_torn += 1  # a copy torn by a write the signature missed: try next poll (review S5)
                return None
            conn.execute("PRAGMA query_only = ON")
            if not self._plain_table(conn):
                return None
            columns = [row[1] for row in conn.execute("PRAGMA table_info(conversation_summaries)")]
            if not columns:
                self.stats.db_no_table += 1
                return None
            present = [c for c in SUMMARY_COLUMNS if c in columns]
            self.stats.db_missing_columns += len(SUMMARY_COLUMNS) - len(present)
            if self._titles_on and TITLE_COLUMN in columns:
                present.append(TITLE_COLUMN)  # A3b: the opt-in only
            self.stats.db_extra_columns += sum(1 for c in columns if c not in KNOWN_COLUMNS)
            if "conversation_id" not in present:
                return None
            sql = "SELECT " + ", ".join(f'"{c}"' for c in present) + " FROM conversation_summaries LIMIT ?"
            rows = conn.execute(sql, (MAX_ROWS,)).fetchall()
        except sqlite3.Error as error:
            if time.monotonic() > deadline:
                self.stats.db_timeouts += 1
                log.warning("summaries query interrupted after %.0f s", allowance)
            else:
                self._db_error(error)
            return None
        finally:
            conn.close()
        return [self._reduce(dict(zip(present, row))) for row in rows]

    def _plain_table(self, conn) -> bool:
        """A8 (H1): conversation_summaries must be an ordinary table (not a view, not a virtual table) with no generated
        column; anything else is refused, never queried. Other objects in the file are never read: a trigger cannot fire
        under query_only, and a view elsewhere is never selected from."""
        kinds = conn.execute("SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
        target = [(t, sql) for t, name, sql in kinds if isinstance(name, str) and name.lower() == "conversation_summaries"]
        if not target:
            self.stats.db_no_table += 1
            return False
        hostile = (len(target) != 1 or target[0][0] != "table"
                   or not isinstance(target[0][1], str) or VIRTUAL_RX.match(target[0][1]) is not None
                   or any(row[6] != 0 for row in conn.execute("PRAGMA table_xinfo(conversation_summaries)")))  # generated
        if hostile:
            self.stats.db_refused += 1
            log.warning("summaries file refused: not a plain table")
            return False
        return True

    def _reduce(self, row: dict) -> dict:
        """A3b: the identifying and content columns reduced the moment they are read: workspace_uris -> `project` (the salted
        hash), title -> the cleaned title (opt-in only). The raw values are not kept, not even in the rows cache.
        A3d: project_id -> `_pid` (a salted hash, memory only) and `_worktree` (the workspace is an Antigravity worktree),
        both used by fold_worktrees() and removed there."""
        raw = row.pop("workspace_uris", None)
        row["_worktree"] = raw not in (None, "", []) and ag_worktree(projects.workspace_path(raw))
        row["project"] = self._project(raw)
        pid = row.pop("project_id", None)
        row["_pid"] = self.salt.hash(f"antigravity.project_id:{pid}") if isinstance(pid, str) and pid else None
        if TITLE_COLUMN in row:
            title, hits = projects.clean_title(row.pop(TITLE_COLUMN))
            self.sanitizer.hits += hits
            row["title"] = title if self._titles_on else None
        return row

    def _db_error(self, error: Exception) -> None:
        name = getattr(error, "sqlite_errorname", "") or ""
        if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            self.stats.db_busy += 1  # the IDE is writing: try again next poll
        elif name.startswith("SQLITE_CORRUPT"):
            self.stats.db_torn += 1  # a copy torn by a write the signature missed: try next poll (review S5)
        else:
            self.stats.db_errors[type(error).__name__] += 1
            log.warning("summaries error: %s", type(error).__name__)

    def poll(self, get_cursor, *, force_flush: bool = False):
        if not self._present():
            return
        self.stats.db_polls += 1
        rows = self._rows()
        if not rows:
            return
        san = self.sanitizer
        good, parents = [], {}
        for row in rows:
            conv = row.get("conversation_id")
            if not isinstance(conv, str) or not ID_RX.fullmatch(conv):
                self.stats.db_bad_rows += 1
                continue
            parent = row.get("parent_conversation_id")
            if isinstance(parent, str) and ID_RX.fullmatch(parent) and parent != conv:
                parents[conv] = parent
            elif parent not in (None, ""):
                san.count_other("parent_conversation_id")
            good.append((conv, row))
        self.stats.db_rows = len(good)
        fold_worktrees([row for _, row in good], self.stats)  # A3d
        for child in list(parents):  # drop a link that would close a cycle (forged data)
            node, seen = parents[child], {child}
            for _ in range(MAX_DEPTH):
                if node in seen:
                    del parents[child]
                    break
                seen.add(node)
                node = parents.get(node)
                if node is None:
                    break
        now = self.clock()
        groups: dict = {}
        for conv, row in good:
            try:
                groups[run_id_of(conv)] = self._row(conv, row, parents, get_cursor, now)
            except Exception as error:
                self.stats.record_errors[type(error).__name__] += 1
                log.warning("row error: %s", type(error).__name__)
        batch = self._state_batch(SOURCE_SUMMARIES, get_cursor, groups)
        if batch is not None:
            yield batch

    def _row(self, conv: str, row: dict, parents: dict, get_cursor, now: datetime) -> list | None:
        """The events this row (and its transcript cursor) stand for now, or None when nothing they are built from changed
        (the state cursor keeps what was emitted for it)."""
        modified = parse_seconds(row.get("last_modified_time"))
        cur = get_cursor(self.salt.cursor_id(f"{SOURCE_TRANSCRIPT}:{transcript_rel(conv)}"))
        tstate = _FileState.from_extra(cur.extra) if cur else None
        due = modified is not None and (now - _ts_datetime(modified)).total_seconds() >= self.grace_s
        quiet = self._quiet_from(tstate, modified if due else None, now)
        signature = (tuple(sorted(row.items(), key=lambda kv: kv[0])), cur.extra_json() if cur else None,
                     parents.get(conv), _family_root(parents, conv), due, quiet)
        if self._seen.get(conv) == signature:
            return None  # nothing it is built from changed: the events are the ones already yielded (and counted)
        self._seen[conv] = signature
        san = self.sanitizer
        run_id = run_id_of(conv)
        status = san.enum(row.get("status"), SUMMARY_STATUSES | {schema.OTHER}, "summary_status")
        if row.get("last_modified_time") is not None and modified is None:
            self.stats.bad_ts += 1
        depth = san.integer(row.get("nesting_depth"), 0, 64)
        killed = row.get("killed")
        if san.integer(row.get("not_fully_idle"), 0, 10 ** 6):
            self.stats.not_fully_idle += 1  # unmapped: no fixture-backed meaning yet
        out = []
        started = {"session_id": conv.lower() if schema.UUID_RX.fullmatch(conv.lower()) else None, "controllable": [],
                   "spawn_depth": depth, "project_label": row.get("project")}
        if tstate is not None and tstate.started:
            if tstate.last_ts or modified:
                # the transcript wrote run.started with the real start: this one (same id) only fills its null spawn_depth
                out.append(self._build("run.started", SOURCE_SUMMARIES, conv, parents, run_id,
                                       tstate.first_ts or tstate.last_ts or modified, started))
        elif due:  # no transcript read yet, and the transcript reader had its chance: the row itself is the run
            out.append(self._build("run.started", SOURCE_SUMMARIES, conv, parents, run_id, modified, started))
        if status == SUMMARY_IDLE:
            if tstate is None or not tstate.last_ts:
                self.stats.idle_without_transcript += 1
            elif tstate.last_status == "DONE":
                ts = tstate.last_ts
                out.append(self._build("run.status", SOURCE_SUMMARIES, conv, parents, f"{run_id}:{ts}:idle:", ts,
                                       {"status": "idle"}))
            else:
                self.stats.idle_last_step_not_done += 1  # the brief's rule: idle needs the last step DONE
        end_ts = modified or (tstate.last_ts if tstate else None)
        if killed == 1 and end_ts:
            out.append(self._build("run.ended", SOURCE_SUMMARIES, conv, parents, f"{run_id}:killed", end_ts,
                                   {"outcome": "cancelled"}))
        elif killed not in (None, 0, 1):
            san.count_other("killed")
        title = row.get("title") if self._titles_on else None
        if title:  # A3b, opt-in only: the DB's title as an observation (a salted hash in its key, never the text)
            out.append(self._build("run.title", SOURCE_SUMMARIES, conv, parents,
                                   f"{run_id}:antigravity-db:{self.salt.hash(title)}", modified or to_ts(now),
                                   {"title": title, "title_source": "antigravity-db"}))
            self.stats.titles_kept += 1
        if quiet is not None and killed != 1:
            # 1 ms after the last step, so it sorts after that step's own observations (an idle at the same ts); the key
            # names the step it follows, so a later step's observation reopens the run and its own quiet end is new
            out.append(self._build("run.ended", SOURCE_SUMMARIES, conv, parents, f"{run_id}:quiet:{quiet}",
                                   _plus_ms(quiet), {"outcome": "unknown"}))
            self.stats.quiet_ends += 1
        return out

    @staticmethod
    def _quiet_from(tstate, db_only_ts, now: datetime) -> str | None:
        """The last activity's ts if the run has been quiet long enough for a quiet end, else None."""
        if tstate is not None and tstate.last_ts:
            last, limit = tstate.last_ts, QUIET_RUNNING_S if tstate.last_status == "RUNNING" else QUIET_S
        elif tstate is None and db_only_ts:
            last, limit = db_only_ts, QUIET_S  # a DB-only run (no transcript): its row's last change is all there is
        else:
            return None
        return last if (now - _ts_datetime(last)).total_seconds() >= limit else None


def _short(event_id: str) -> str:
    return event_id.replace("-", "")[:20]  # 80 bits: enough to tell a run's few events apart, about half the state size


def _emitted_id(event: dict) -> str:
    """What the state cursor remembers of an emitted event: its short id, plus (A3b) for a run.started a digest of its data,
    so a run.started whose data gained a field (the project hash) is yielded again and the store fills it in. The digest
    covers reduced values only (hashes, enums, ids)."""
    if event["type"] != "run.started":
        return _short(event["event_id"])
    digest = hashlib.sha256(json.dumps(event["data"], sort_keys=True).encode()).hexdigest()[:8]
    return f"{_short(event['event_id'])}:{digest}"


def _plus_ms(ts: str) -> str:
    return to_ts(_ts_datetime(ts) + timedelta(milliseconds=1))


def _ts_datetime(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
