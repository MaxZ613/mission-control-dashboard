"""Stage 5.1 C5b: the loop runner (core/agents/loop_runner.py) wired into the launcher, the collector and the server.

docs/briefs/s5-c5b-runner-wiring.md; contracts: docs/briefs/s5-c5a-report.md "How it works" (commands, events, the 9-point
contract) and "The view model"; C4's functions (core/agents/loops.py); plan docs/v5-stage5-1-plan.md section 5-7.

One `LoopRun` per loop run owns one `LoopRunner`. The launcher's monitor thread calls `LoopWiring.tick()` once a tick
(outside the launcher lock); the routes call the prepare/commit/stop methods on the channel threads. Each run has its own
lock; the lock order is always the run's lock, then the launcher's (never the other way round).

How a command is carried out:
  StartChild   a proposer (a `claude -p` run from the committed loop-proposer template, in a non-cone sparse worktree
               without immutable/ and data/private/, in a NAMED job: it survives a collector restart and is re-adopted) or
               an eval (the frozen grader's eval.py from a fresh export at the pin, run with the dashboard's venv python -I
               in the loop's fixed working folder, in an anonymous kill-on-close job: lost at a restart, re-run once by the
               runner). Contract 1, 7, 8: the key is the idempotency token; the child is saved (write-ahead) before the
               spawn; a refused key is never remembered.
  KillChild    the child's job is terminated (the whole tree, by its job: never a pid or an image name); its end comes on
               a later tick. A key the wiring never started gets its end at once (contract 2: an end for every kill).
  RunPreGates  C4's diff and export functions with LoopGitRunner; an ExportError is export_error, never a crash.
  Cards        loop.card events (the server counts waiting cards from them); the decision is only ever built from a
               Hello-proved card commit (`card_commit`), after the card is checked to be the pending one.
  SetActive    the dashboard's state moved (the runner's record); then refs/heads/mc-loop/active is mirrored with
               `git update-ref <new> <expected old>`; a mismatch is shown ("differs") and the state wins.
  EmitEvent    collector events (schema C5b block) on the loop's run; RaiseAlert ends the loop's run as failed, which is
               the alert, through the normal (rate-limited) attention path.
Restarts (contract 6, 9): ends of children that finished while the collector was down are delivered first, then `alive`
is computed from re-adoption, then `restarted(alive)`.

Item 11: every claude call a loop makes carries MC_LOOP_RUN=<run_id>:<iteration>:<key> (the eval child passes it on to
its model calls); `marker_parent` lets the hook ingest file a marked session under the loop's run.

5.2 D1, the lasting lineage (core/agents/lineage.py, docs/briefs/s5-2-d1-lineage.md): one append-only JSON-lines file per
loop repo in <launch folder>/loops/lineage/. After every save of a run (so on each new version, each status change and
each SetActive) the run's record is folded into its repo's file (`_lineage_sync`, idempotent: a failed write is planned
again on the next save, counted, logged without content and shown as "history incomplete"). Pruning runs never touches
these files. On the first load with no lineage file, today's state is migrated once (`_lineage_migrate`), after a copy
of the state file is kept as launches.json.pre-lineage. Version numbers come from the store from D1 on (`number_floor`).

5.2 D8 (docs/briefs/s5-2-d8-collector-leftovers.md): the time limit counts the monotonic time each tick ran the loop
(`_count_elapsed`; a sleep or a restart counts nothing); old candidate refs are pruned at a safe moment
(`prune_candidate_refs`); a failed `git worktree add` takes its branch back; a child still "starting" at a restart is
re-checked by its stdout file (`_may_have_run`); and a repo's lock (`_repo_lock`) keeps a new run's start out of a card
decision's stale check and ref move.

5.2 D2, typed self-improvement memory (docs/briefs/s5-2-d2-typed-sim.md): the writer names its try's kind on its final
line (`claimed_of`: one fixed word, else not given; the text is never kept); the pre-gates count the edit (`edit_shape_of`:
counts only, no path) for the derived kind; the writer's frame (`tried_doc`, NOTES_DIR/tried.json) gives each earlier try's
claimed kind, target slices and practice and check numbers, each field NOT_KEPT when it was decided at or after that try's
unseen look (`frame_shown`); the timeline answer carries the transfer view (lineage.transfer_view).
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import stat
import statistics
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from . import jobs as saved_jobs
from . import launcher as L
from . import loop_runner as lr
from . import lineage, loops, projects, schema, stage_checks, winsec
from . import loop_gates
from . import presence as P
from .launch_jobs import clean_env, job_name

logger = logging.getLogger(__name__)

MARKER_ENV = "MC_LOOP_RUN"
MARKER_RX = re.compile(r"[A-Za-z0-9_-]{1,64}:[0-9]{1,6}:[A-Za-z0-9_-]{1,64}")
MARKER_TTL_S = 3600.0  # a marker still files a session this long after its child ended (late hook posts)
MAX_LOOPS = 2  # loops running at once (the brief); a loop's own record holds no run slot, its children do
MAX_RUNS_KEPT = 50  # loop runs kept in the state file (ended ones go first)
PROPOSER_TEMPLATE = "loop-proposer"
LOOPS_DIR = "loops"  # <launch folder>/loops/<run id>/ (private: inherits the launch folder's ACL)
HIDDEN_PREFIX = "mc-loop-hidden-"  # C7a: hidden-test leftovers in %TEMP%, swept at the collector's start
MAX_NOTES_BYTES = 256 * 1024
MAX_DRIVER_BYTES = 32 * 1024
MAX_ITEM_EVENTS = 200
MAX_COMMITS = 20
# 5.2 D8 (E-7): the loop's time limit counts the time a collector ran it, by the monotonic clock, one tick at a time
# (about TICK_S). A step longer than this between two ticks is time the process did not run (a sleeping or hibernating
# PC, a suspended process) and counts nothing; the time between two collectors (a restart) is never counted.
ELAPSED_GAP_S = 120.0
# 5.2 D8 (E-9): the candidate refs (refs/heads/mc-loop/<run>/<key>) a loop repo keeps. After a run ends (and at the
# collector's start) the newest KEEP_CANDIDATE_REFS stay; older ones go unless protected (a waiting card, a run that is
# live or still owes an end, the lineage's active, approved, shadow or once-active versions); at most PRUNE_BATCH a pass.
KEEP_CANDIDATE_REFS = 100
PRUNE_BATCH = 100
CANDIDATE_REF_RX = re.compile(r"refs/heads/mc-loop/([0-9a-f]{8})/(w[0-9]{1,7}-[a-z0-9-]{1,40})")
MAX_EVAL_OUT = loops.MAX_EVAL_BYTES
STATE_FORMAT = 1
CHILD_STATUSES = ("starting", "running", "ended")
LIVE_STATUSES = ("starting", "running")
MAX_ANCESTRY = 4  # C9: loop_of_process looks this many parents up (eval python -> claude; a pipeline slot is deeper)
DECISIONS = ("approve", "turn_down")
MIRRORS = ("ok", "differs", "unknown")
ACTIVE_REF = "refs/heads/mc-loop/active"
ZERO_OID = "0" * 40
NOTES_DIR = "mc-loop-notes"  # the proposer's copy of its parent's practice failure notes (never in its snapshot)
LOOP_PREPARE_KEYS = frozenset({"repo", "pin", "iterations", "best_of", "cost_cap_usd", "plateau", "models", "privacy",
                               "repeats", "start"})
# RG: repeats is optional (1 when absent); S5 start-from: start too (the default when absent)
LOOP_PREPARE_REQUIRED = LOOP_PREPARE_KEYS - {"privacy", "repeats", "start"}
START_CHOICES = ("approved", "pin")  # S5 start-from: the approved version's rules on the pin, or the pin as is
START_REF = "refs/heads/mc-loop/{run_id}/start"  # the run-scoped ref of a start commit (never main, never HEAD)
MAX_OIDS_CACHED = 4000  # per repo: commit -> its harness/ tree oid (a commit's tree never changes)
LABEL_WORDS = 6  # the grader's short name: the eval baseline commit's subject, first words
# S5 fix round L5: a subject with a path-like token (a slash, a backslash or a dot-extension) is never shown
PATH_LIKE = re.compile(r"[/\\]|\w\.[A-Za-z0-9]{1,8}\b")
MAX_TREE_DEPTH = 16  # S5 fix round L3: harness/ subfolders read from git objects, at most this deep
NO_START = "The loop's start commit could not be recorded. Nothing was started."
CARD_PREPARE_KEYS = frozenset({"run_id", "card_id", "decision", "privacy"})
# 5.2 D3 (plan §6, docs/briefs/s5-2-d3-states.md): the promotion moves, each under its own Hello purpose, and the card
# decision under its own (no longer the launch purpose: 5.1's stated limit closed). Nothing here is ever reachable from a
# launch request (launcher.REQUEST_KEYS has no such kind; tests/test_s5_2_trust_line.py pins it).
CARD_PURPOSE = P.CARD
PROMOTE_PURPOSE = {"go_live": P.GOLIVE, "revert": P.REVERT, "shadow": P.SHADOW}
PROMOTE_PREPARE_KEYS = frozenset({"repo", "action", "target", "privacy"})
TARGET_LINE = "Target: "  # every promotion and card summary opens with these two fixed lines (the signature covers both)
ACTIVE_LINE = "Active commit: "
NO_ACTIVE = "none"  # the record holds no active version yet
UNKNOWN_ACTIVE = "unknown"  # the record could not be read (a card still goes on; a promotion is refused)
STOP_THE_RUN = "Stop the run first: a loop run on this repository is live."
SHADOW_BUSY = "A shadow test is running on this repository: wait for it, or end it early."
SHADOW_NO_RUN = ("A shadow test is running on this repository: no new loop run starts until it ends (or you end "
                 "it early).")
SHADOW_ITEM_S = 1.0  # fix round 1: a shadow eval that writes no running cost is taken to score one item a second
MAX_CALLS_IN_FILE = 10_000_000  # 5.2 D3q (L2): a running file's call counts beyond this are not believed
SHADOWED = ("That version already had its shadow test; its result is on the card. Nothing was changed.")
SHADOW_VERDICTS = ("no_worse", "worse")  # a finished shadow: one per version
ACTIVE_MOVED = "The active version changed since the summary was shown. Nothing was changed: prepare it again."
NO_HISTORY = "This loop's history can't be read, so nothing can be made live or put back. Nothing was changed."
NO_FRESH = ("This loop has no fresh items, so a shadow test isn't possible. You can still make the version live "
            "with Go live.")
# 5.2 D3q (M1): the pinned grader's manifest is missing, malformed or counts fewer fresh days than the next batch needs
NOT_ENOUGH_FRESH = ("Not enough fresh {noun} in the frozen grader yet for a shadow test. You can still make the "
                    "version live with Go live.")
UNREAD = "unread"  # 5.2 D3q: the pinned shadow folder could not be read now (git failed); never cached
SHADOW_SPENT_FILE = "spent.json"  # 5.2 D3q: in the shadow's folder, its spend before the running eval
SHADOW_DIR = "shadow-{stem}"  # <launch folder>/loops/shadow-<16 hex>/: one shadow's exports and output (deleted after)
MAX_PROMOTION_VIEW = 20  # candidates and revert targets in a promotion view (the newest)
# 5.2 D5 (plan §8): A/B, two versions scored paired on the same items, started with Hello under its own purpose
AB_PURPOSE = P.AB
AB_PREPARE_KEYS = frozenset({"repo", "a", "b", "split", "privacy"})
AB_SPLIT_WORDS = {"dev": "check", "holdout": "unseen"}  # the two splits an A/B may use (loop_gates.AB_SPLITS)
AB_BUSY = "An A/B comparison is running on this repository: wait for it, or end it early."
AB_NO_RUN = ("An A/B comparison is running on this repository: no new loop run starts until it ends (or you end it "
             "early).")
AGAINST_LINE = "Against: "  # an A/B summary's third and fourth fixed lines (version A's id, the split)
SPLIT_LINE = "Split: "
AB_DIR = "ab-{stem}"  # <launch folder>/loops/ab-<16 hex>/: one A/B's exports and output (deleted after)
MAX_AB_VIEW = 20  # A/B answers in a view (the newest)
MAX_AB_OPTIONS = 50  # versions offered to compare (the newest)
BOUNDS = {"iterations": (1, 50), "best_of": (1, 3), "cost_cap_usd": (0.5, 200.0), "plateau": (1, 20)}
NO_PYTEST = "The dashboard's Python has no pytest, which the loop's checks need: install it into .venv."
NOT_PENDING = "That card is no longer waiting: it was replaced or already decided."
# C9 fix round E-3: a waiting card of a run that a newer run (or a moved approved version) overtook
STALE_NEWER_RUN = "That card is stale: a newer loop run started on this repository after it was made. Nothing was changed."
ACTIVE_CHANGED = ("The approved version changed since the summary was shown. Prepare the launch again: nothing was "
                  "started.")  # 5.2 D8
STALE_RUNNING ="That card is stale: another loop run on this repository is running. Nothing was changed."
STALE_MOVED = "That card is stale: the approved version changed since this run last set it. Nothing was changed."
STALE_UNCHECKED = "The approved version could not be checked, so the card was not decided. Try again."
# C9 fix round S-2: the proposer's worktree add, sparse-checkout and checkout never write a link (a link in the tree is
# checked out as a plain file holding its target)
NO_LINKS = ("-c", "core.symlinks=false")
EXPORT_HONESTY = "Export: each file is written from git cat-file, so the loop repo's own git settings never run."
SNAPSHOT_EXCLUDE = (*L.SNAPSHOT_EXCLUDE, f":(exclude,icase){NOTES_DIR}", f":(exclude,icase,glob){NOTES_DIR}/**")
# every git call on the loop repo: no hooks and no fsmonitor command from its own .git/config (review L5)
NO_HOOKS = ("-c", "core.hooksPath=", "-c", "core.fsmonitor=false")
# H1 fix round: the proposer reads ONLY its worktree (an absolute allow per read tool, in the one form the C5b probe saw
# Claude Code honour on Windows: lower-case drive, no colon); every other read is refused by dontAsk
ARGV_MAX_CHARS = 30_000  # below the Windows command-line limit (32,767 characters): a longer list fails closed
# S5 item 1: the proposer's list of what was already tried from its parent (NOTES_DIR/tried.json, beside failures.json)
TRIED_FILE = "tried.json"
MAX_TRIED = 5  # the newest siblings only
MAX_TRIED_DIFF_LINES = 120
MAX_TRIED_DIFF_BYTES = 8 * 1024
MAX_TRIED_BYTES = 32 * 1024  # the whole file; the oldest entries go first
CUT_LINE = "(cut)"
NOT_KEPT = "not kept"
CRASHED_WORDS = "Crashed before its scoring finished"
BEST_OF_WORDS = "Not picked: another try from the same parent did better on the check score"
# The leak rule: a sibling that stopped before any look at the unseen items may say its gate's own words; anything
# decided at or after that look says only NOT_KEPT. check_score and best_of are decided on the check items; the three
# below look at the unseen items. Every runner gate is in exactly one of the two sets (a test holds them to GATE_NAMES).
BEFORE_UNSEEN_GATES = frozenset({"scope", "tamper", "repeat", "budget", "rung", "hard_checks", "check_score", "best_of",
                                 "repeat_kind"})  # 5.2 D2: the new skip rule runs right after the practice score
# 5.2 D2: each field of a try in the frame and the SIM stamp (loop_runner.SIM_FIELDS) of the moment it was decided; a
# field decided at or after the try's first unseen look says only NOT_KEPT (tried_doc)
FRAME_STAMPS = {"kind": "claimed", "target_slices": "train", "practice": "train", "check": "dev"}
MAX_SHAPE_DIFF_BYTES = 256 * 1024  # the -U0 diff read for the edit's counts (a longer one is cut: the kind is "other")
UNSEEN_GATES = frozenset({"noise_floor", "paired", "item_check",
                          "cost_quality", "slice_guard"})  # 5.2 D5: both decided after the unseen look
# A pending (carded) or approved version is not a sibling (approval makes it the new parent); start and candidate
# versions have no verdict yet.
NOT_SIBLINGS = frozenset({"start", "candidate", "carded", "approved"})
# S5 item 2: the card's harness diff against the active version
LINEAGE_DIR = "lineage"  # <launch folder>/loops/lineage/<repo id without "h:">.jsonl (5.2 D1)
PRE_LINEAGE_SUFFIX = ".pre-lineage"  # the state file's copy, kept, made before the one-time migration
MIGRATED_SUFFIX = ".migrated.json"  # the migration's counts, beside each repo's lineage file
MIGRATED_MARKER = ".migrated"  # fix round 3: written last; until it exists no lineage line is written anywhere
TORN_SUFFIX = ".torn"  # fix round 4: a file's bytes as found, kept when a torn last line was taken off
MAX_TORN_COPIES = 5  # 5.2 FX1 (D9 E-L5): <id>.torn, then <id>.2.torn ... <id>.5.torn; never one over another
INCOMPLETE_SUFFIX = ".incomplete"  # fix round 10: an append failed once (kept across restarts)
LEFTOVER_SUFFIXES = (".jsonl", MIGRATED_SUFFIX, TORN_SUFFIX, INCOMPLETE_SUFFIX)  # what a killed migration may leave
LINEAGE_ANSWER_ENTRIES = 1000  # the lineage route's newest entries per answer (the rest counted as truncated)
LINEAGE_ANSWER_BYTES = 3 * 1024 * 1024  # below the server's 4 MiB loop answer cap
LINEAGE_ANSWER_NODES = 150_000  # D1 review 10: under api._loop_json's 200,000-item budget, with room for the rest
TIMELINE_VERSIONS = 2000  # per loop on the timeline (newest first; the rest counted)
MAX_OUTER_VIEW = 200  # 5.2 D4: the newest recorded free checks and pieces of advice per answer
MAX_PATCH_LINES = 400
MAX_PATCH_BYTES = 32 * 1024
MAX_PATCHES_CACHED = 32


class WiringError(L.LaunchError):
    """A refusal a route answers with (status, fixed error word, plain sentence)."""


# --- the marker ---------------------------------------------------------------------------------------------------------------
def marker_key(key: str) -> str:
    """A runner work key as the marker's third part: dots become hyphens (reversible: a key's labels hold no hyphen)."""
    return key.replace(".", "-")


def make_marker(run_id: str, iteration: int, key: str) -> str | None:
    marker = f"{run_id}:{int(iteration)}:{marker_key(key)}"
    return marker if MARKER_RX.fullmatch(marker) else None


def valid_marker(value) -> str | None:
    return value if isinstance(value, str) and MARKER_RX.fullmatch(value) else None


# --- harness diffs (S5 items 1 and 2) -----------------------------------------------------------------------------------------
def cut_text(data: bytes, complete: bool, max_lines: int, max_bytes: int) -> tuple[str, bool]:
    """git's output as text, at most `max_lines` whole lines and `max_bytes` UTF-8 bytes; True when anything was left
    out (or git's own output was already cut: `complete` False)."""
    text = data.decode("utf-8", "replace")
    lines = text.splitlines(keepends=True)
    kept, size = [], 0
    for line in lines[:max_lines]:
        n = len(line.encode("utf-8"))
        if size + n > max_bytes:
            break
        kept.append(line)
        size += n
    return "".join(kept), (not complete) or len(kept) < len(lines)


def harness_diff(git: Callable, repo: Path, base: str, commit: str, max_lines: int,
                 max_bytes: int) -> tuple[str, bool] | None:
    """`git diff <base> <commit> -- harness/` (no hooks, fsmonitor, external diff or textconv; the loop repo's git
    runner), cut at the bounds: (text, cut), or None when git could not give it."""
    if not (isinstance(base, str) and loops.COMMIT_RX.fullmatch(base)
            and isinstance(commit, str) and loops.COMMIT_RX.fullmatch(commit)):
        return None
    done = git(repo, [*NO_HOOKS, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", base, commit,
                      "--", loops.HARNESS], max_out=max_bytes + 1)
    if getattr(done, "code", 1) != 0:
        return None
    return cut_text(done.out, bool(getattr(done, "complete", False)), max_lines, max_bytes)  # unknown: cut (closed)


def edit_shape_of(git: Callable, repo: Path, parent: str, commit: str, name_status, numstat) -> dict | None:
    """5.2 D2: the edit's counts (loop_gates.edit_shape) from `git diff -U0 <parent> <commit> -- harness/` (no hooks,
    fsmonitor, external diff or textconv, fixed a/ and b/ prefixes whatever the repo's config says), read at most
    MAX_SHAPE_DIFF_BYTES (a longer or unknown-length output counts as cut). None when git could not give it. The diff
    text and its paths never leave this function: only counts do."""
    if not (isinstance(parent, str) and loops.COMMIT_RX.fullmatch(parent)
            and isinstance(commit, str) and loops.COMMIT_RX.fullmatch(commit)):
        return None
    # (core.quotePath=false: a non-ASCII file name is printed unquoted, so its lines are counted)
    done = git(repo, [*NO_HOOKS, "-c", "core.quotePath=false", "diff", "-U0",
                      "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                      "--src-prefix=a/", "--dst-prefix=b/", parent, commit, "--", loops.HARNESS],
               max_out=MAX_SHAPE_DIFF_BYTES)
    if getattr(done, "code", 1) != 0:
        return None
    out = getattr(done, "out", b"") or b""
    return loop_gates.edit_shape(name_status, numstat, out.decode("utf-8", "replace"),
                                 getattr(done, "complete", False) is True)


def claimed_of(raw: bytes) -> str:
    """5.2 D2: the writer's claimed try kind from its CLI stdout: the final JSON result's `result` text, read only through
    loop_gates.claimed_kind (one of its fixed words, else NOT_GIVEN). The text itself is never kept, logged or returned."""
    try:
        text = raw.decode("utf-8").strip()
    except (UnicodeDecodeError, AttributeError):
        return loop_gates.NOT_GIVEN
    for candidate in (text, text.rsplit("\n", 1)[-1] if "\n" in text else None):
        if not candidate:
            continue
        try:
            doc = json.loads(candidate)
        except (ValueError, RecursionError):
            continue
        if isinstance(doc, dict) and doc.get("type") == "result":
            return loop_gates.claimed_kind(doc.get("result"))
    return loop_gates.NOT_GIVEN


def _is_link(path: Path) -> bool:
    return os.path.islink(path) or bool(getattr(os.path, "isjunction", lambda _p: False)(path))


def _plain_dir(path: Path) -> bool:
    return not _is_link(path) and stat.S_ISDIR(os.lstat(path).st_mode)


def write_regular(path: Path, data: bytes) -> bool:
    """Write `data` to a new regular file at `path`. An existing regular file is replaced; a link, a junction or
    anything else already there is refused (False), and the file is created with O_EXCL, so no write follows a link
    made in between."""
    if os.path.lexists(path):
        if _is_link(path) or not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        os.unlink(path)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0),
                     0o600)
    except OSError:
        return False
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return True


REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _reparse(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def _plain_folder(path: Path) -> bool:
    """C9 fix round S-1: a real folder: not a link, a junction or any other reparse point (never followed)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not _is_link(path) and not _reparse(st)


def holds_link(root: Path, limit: int = 100_000) -> bool:
    """C9 fix round S-2: True when anything under `root` (never followed) is a link, a junction or another reparse point,
    or the tree could not be read in full (fail closed). The worktree's own `.git` file is a plain file."""
    stack, seen = [Path(root)], 0
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return True
        for entry in entries:
            seen += 1
            if seen > limit:
                return True
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                return True
            if stat.S_ISLNK(st.st_mode) or _reparse(st) or _is_link(Path(entry.path)):
                return True
            if stat.S_ISDIR(st.st_mode):
                stack.append(Path(entry.path))
    return False


def read_regular(path: Path, limit: int) -> bytes | None:
    """C9 fix round S-2: a regular file's bytes (never through a link or a reparse point), at most `limit`; else None."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or _is_link(path) or _reparse(st) or st.st_size > limit:
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        return None
    return data if len(data) <= limit else None


def copy_regular(src: Path, folder: Path, name: str, limit: int) -> bool:
    """C9 fix round S-2: copy a regular file (read_regular) to folder/name as _write_tried writes: the folder must be a
    plain folder (made when missing), and the file is written with write_regular (no link followed, none replaced)."""
    data = read_regular(src, limit)
    if data is None:
        return False
    try:
        if os.path.lexists(folder) and not _plain_dir(folder):
            return False
        folder.mkdir(exist_ok=True)
        return write_regular(folder / name, data)
    except OSError:
        return False


def remove_folder_in(top: Path, name: str) -> bool:
    """C9 fix round S-1: delete top/name and nothing outside it. Both must be plain folders (no link, junction or other
    reparse point: refused, never followed), and top/name must resolve to a direct child of top resolved. True when it is
    gone (or was never there)."""
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\\" in name or ":" in name:
        return False  # the name is checked before any path is made from it
    if not os.path.lexists(top):
        return True  # no top: nothing below it either
    if not _plain_folder(Path(top)):
        return False  # a linked top is never walked into
    path = Path(top) / name
    if not os.path.lexists(path):
        return True
    if not _plain_folder(path):
        return False
    try:
        if path.resolve(strict=True).parent != Path(top).resolve(strict=True):
            return False
        loops.remove_tree(path)
    except OSError:
        return False
    return not os.path.lexists(path)


class PatchCache:
    """A small least-recently-used map (thread-safe): the newest `limit` entries stay."""

    def __init__(self, limit: int):
        self.limit = limit
        self._items: dict = {}
        self._mu = threading.Lock()

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key):
        with self._mu:
            value = self._items.pop(key, None)
            if value is not None:
                self._items[key] = value  # now the newest
            return value

    def put(self, key, value) -> None:
        with self._mu:
            self._items.pop(key, None)
            self._items[key] = value
            while len(self._items) > self.limit:
                del self._items[next(iter(self._items))]

    def clear(self) -> None:
        with self._mu:
            self._items.clear()


def reached_unseen(version: Mapping) -> bool:
    """The version got as far as a look at the unseen items: only the check-score winner does, right after its passed
    check_score line (a pre-gate failing there, such as a hard check on the unseen items, was decided at the look).
    Second guard, whatever the (trimmed) gate lines say: anything the unseen look leaves behind (an unseen score, the
    per-item results, a noise judgement) or a card (carded, superseded, rejected, approved) counts too."""
    if version.get("status") in ("carded", "superseded", "rejected", "approved"):
        return True
    if (version.get("scores") or {}).get("holdout") is not None or version.get("judgement") is not None \
            or version.get("holdout_items") is not None or version.get("holdout_passes") is not None:
        return True
    sim = version.get("sim")
    if isinstance(sim, Mapping) and (sim.get("at") or {}).get("look") is not None:
        return True  # 5.2 D2: its unseen look was stamped, whatever else the record says
    return any(line.get("gate") == "check_score" and line.get("passed") for line in version.get("lines") or ())


def frame_shown(version: Mapping, field: str) -> bool:
    """5.2 D2, the leak rule per field: may the writer's frame show `field` (FRAME_STAMPS) of this try? Yes when the try
    never had an unseen look, or the field was decided (stamped) before its first one; no when it was decided at or after
    that look, or carries no stamp while a look was stamped (out of order: decided when, nobody knows). A try saved
    before D2 has no stamps: its practice and check numbers show as in 5.1 (both are decided before any look)."""
    sim = version.get("sim")
    if not isinstance(sim, Mapping):
        return True
    at = sim.get("at") or {}
    look = at.get("look")
    if look is None:
        return True
    stamp = at.get(FRAME_STAMPS[field])
    return isinstance(stamp, int) and stamp < look


def tried_outcome(version: Mapping) -> str:
    """The leak rule (brief S5 item 1), as an allow-list: a gate's own words only for a turn-down at a gate before the
    unseen look, by a version that never reached it; a crash before it says so; everything else (the unseen gates, a
    user decision, a superseded or dropped card) is NOT_KEPT."""
    if reached_unseen(version):
        return NOT_KEPT
    gate = version.get("gate") or {}
    if version.get("status") in ("turned_down", "not_picked") and gate.get("gate") in BEFORE_UNSEEN_GATES \
            and isinstance(gate.get("reason"), str):
        if gate["gate"] == "best_of":  # the runner's words name the winner's number: no sibling numbers (see tried_doc)
            return BEST_OF_WORDS
        return gate["reason"][:300]
    if version.get("status") == "crashed":
        return CRASHED_WORDS
    return NOT_KEPT


def tried_siblings(versions: Mapping[str, Mapping], parent: int) -> list[Mapping]:
    """The newest MAX_TRIED versions built from `parent` that have a verdict (newest first)."""
    mine = [v for v in versions.values() if v.get("parent") == parent and v.get("number") != parent
            and v.get("status") not in NOT_SIBLINGS]
    return sorted(mine, key=lambda v: v["number"], reverse=True)[:MAX_TRIED]


def tried_doc(versions: Mapping[str, Mapping], parent: int,
              diff: Callable[[str, str], tuple[str, bool] | None]) -> bytes | None:
    """NOTES_DIR/tried.json for a proposer building on `parent`, from the runner's state only (versions, parent, status,
    gate, practice and check scores): None when nothing was tried from it yet. `diff(parent_commit, commit)` is the
    harness diff, bounded (harness_diff). Nothing here comes from an eval file or an unseen score.

    Why a sibling's diff can't carry unseen information: the diff is text an earlier proposer wrote, and no proposer
    ever saw the unseen items or their results (they are not in its sparse worktree, reading them is denied, and its
    prompt and notes carry practice and check numbers only). So it holds only what that proposer knew; read back beside
    its outcome it says nothing about the unseen items beyond the one bit of NOT_KEPT. The wiring computes it from the
    two commits: the sibling never writes or edits it.

    Why entries carry no version numbers (fix round M1): a gap in the numbering of one parent's siblings means
    versions were built in between on a pending card, i.e. that the older sibling got a card and passed the unseen
    gates; numbers in order mean it did not. That would be a second bit. So entries are numbered by place ("try": 1 is
    the newest) and no outcome names another version (BEST_OF_WORDS).

    5.2 D2 (the typed summary, format lineage.SIM_FORMAT): each entry also has the writer's claimed `kind` (a fixed word;
    None for a try saved before D2) and its `target_slices` (the practice slices it gained most on, from practice results
    only; None before D2). The leak rule holds per field (`frame_shown`): a field decided at or after the try's first
    unseen look says only NOT_KEPT. The derived kind, the mismatch flag, the check label, the skip rule's counts and every
    unseen number (scores, gains, bars, labels, looks) stay out: they are the dashboard's, not the writer's."""
    base = versions.get(str(parent))
    siblings = tried_siblings(versions, parent)
    if base is None or not siblings:
        return None

    def score(v: Mapping, split: str):
        value = (v.get("scores") or {}).get(split)
        return round(float(value), 3) if _num_ok(value, -1e9, 1e9) else None

    def field(v: Mapping, name: str, value):
        return value if frame_shown(v, name) else NOT_KEPT
    entries = []
    for place, v in enumerate(siblings, start=1):
        got = diff(base["commit"], v["commit"])
        text = None if got is None else got[0] + (f"{CUT_LINE}\n" if got[1] else "")
        sim = v.get("sim") if isinstance(v.get("sim"), Mapping) else {}
        claimed = sim.get("claimed")
        targets = sim.get("targets")
        entries.append({"try": place,
                        "kind": field(v, "kind", claimed if claimed in loop_gates.CLAIMED_KINDS else None),
                        "target_slices": field(v, "target_slices", [t for t in targets[:loop_gates.MAX_TARGETS]
                                                                     if isinstance(t, str) and loops.METRIC_RX.fullmatch(t)]
                                               if isinstance(targets, list) else None),
                        "harness_diff": text,
                        "practice": field(v, "practice", {"version": score(v, "train"), "parent": score(base, "train")}),
                        "check": field(v, "check", {"version": score(v, "dev"), "parent": score(base, "dev")}),
                        "outcome": tried_outcome(v)})
    while True:
        data = json.dumps({"format": lineage.SIM_FORMAT, "parent": int(parent), "tried": entries}, indent=1,
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(data) <= MAX_TRIED_BYTES or not entries:
            return data if entries else None
        entries.pop()  # the oldest goes first


# --- small helpers --------------------------------------------------------------------------------------------------------
def short(run_id: str) -> str:
    return run_id.replace("-", "")[:8]


# --- the candidate ref prune's pure parts (5.2 D8, E-9) -------------------------------------------------------------------
LINEAGE_KEEP_STATES = frozenset({"candidate", "approved", "shadow", "active"})


def candidate_refs(listing: bytes) -> list[tuple[int, str, str]]:
    """(commit date, ref name, commit) of each candidate ref in a `for-each-ref` listing ("<name> <oid> <unix date>"
    lines). Anything else (mc-loop/active, a run's start ref, another shape) is left out, so it is never touched."""
    refs = []
    for line in (listing or b"").decode("utf-8", "replace").splitlines():
        parts = line.split(" ")
        if len(parts) != 3 or not CANDIDATE_REF_RX.fullmatch(parts[0]) or not L.COMMIT_RX.fullmatch(parts[1]):
            continue
        refs.append((int(parts[2]) if parts[2].isdigit() else 0, parts[0], parts[1]))
    return refs


def lineage_protected(store: "lineage.Store") -> set[str]:
    """The commits the lineage still needs: an entry that is active, approved, shadow or still a candidate, one that was
    ever active (plan §4: "start from version X" is any version that is or was active), and the store's active id."""
    return {e["commit"] for e in store.entries.values()
            if e["state"] in LINEAGE_KEEP_STATES or e["was_active"] is True or e["id"] == store.active}


def prune_plan(refs, protected, keep: int | None = None, batch: int | None = None) -> tuple[list, int, int]:
    """(the refs to remove, oldest first; how many unprotected stay; how many are protected). Protected refs are never
    removed and never counted in `keep`; of the others the newest `keep` stay (commit date, then name) and at most
    `batch` of the rest go."""
    keep = KEEP_CANDIDATE_REFS if keep is None else keep
    batch = PRUNE_BATCH if batch is None else batch
    shielded = sum(1 for x in refs if x[2] in protected)
    others = sorted((x for x in refs if x[2] not in protected), key=lambda x: (x[0], x[1]), reverse=True)
    old = list(reversed(others[keep:]))[:max(0, batch)]
    return old, len(others) - len(old), shielded


def _num_ok(value, lo, hi, kind=float) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if kind is int and type(value) is not int:
        return False
    return lo <= value <= hi and value == value


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _times(n: int) -> str:
    """A count of runs in words: "once", "2 times"."""
    return "once" if n == 1 else f"{n} times"


def _role_of(key: str) -> str:
    return "propose" if key.endswith(".propose") else "eval"


def _cost_of(end: Mapping) -> float | None:
    """A child's cost as the runner takes it: a number, or None when it is unknown (fix round M-b)."""
    cost = end.get("cost", 0.0)
    return None if cost is None else float(cost)


def partial_items(out: Path | None) -> int | None:
    """5.2 D3 fix round 1: how many items a running eval has written to its --out so far (`runs[0].items`), or None
    (no file yet, or not readable as one)."""
    if out is None:
        return None
    try:
        with open(out, "rb") as handle:
            raw = handle.read(MAX_EVAL_OUT + 1)
        if len(raw) > MAX_EVAL_OUT:
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    runs = doc.get("runs") if isinstance(doc, dict) else None
    items = runs[0].get("items") if isinstance(runs, list) and runs and isinstance(runs[0], dict) else None
    return len(items) if isinstance(items, dict) else None


def calls_in_flight(out: Path | None) -> int | None:
    """5.2 D3q (L2): how many model calls a running eval's --out says are in flight: `model_calls_started` minus
    `model_calls` (the calls finished and paid), both whole numbers, started never below finished; None when the file
    says nothing about it (no file, no such count, or counts that don't fit)."""
    if out is None:
        return None
    try:
        with open(out, "rb") as handle:
            raw = handle.read(MAX_EVAL_OUT + 1)
        if len(raw) > MAX_EVAL_OUT:
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    started, finished = doc.get("model_calls_started"), doc.get("model_calls")
    if type(started) is not int or type(finished) is not int or not 0 <= finished <= started <= MAX_CALLS_IN_FILE:
        return None
    return started - finished


def partial_cost(out: Path | None) -> float | None:
    """Fix round M-b: the `cost_usd` an eval wrote before it failed (its file need not be valid otherwise), else None
    (unknown: the runner charges the step's estimate)."""
    if out is None:
        return None
    try:
        with open(out, "rb") as handle:
            raw = handle.read(MAX_EVAL_OUT + 1)
        if len(raw) > MAX_EVAL_OUT:
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    cost = doc.get("cost_usd") if isinstance(doc, dict) else None
    return float(cost) if _num_ok(cost, 0, 1000) else None


def worktree_spec(worktree: Path | str) -> str:
    """The worktree as the one absolute rule pattern Claude Code honours on Windows (the C5b probe): `//c/x/y/**` from
    os.path.abspath, forward slashes, the drive letter lower-case and without its colon. Never `//C:/...` or `./**`."""
    text = os.path.abspath(str(worktree)).replace("\\", "/").rstrip("/")
    if loops.RULE_PATH_BAD.search(text) or not text.isascii():
        raise loops.LoopError("The proposer's folder has a character a permission rule can't hold.")
    if re.match(r"[A-Za-z]:/", text):
        spec = f"//{text[0].lower()}{text[2:]}/**"
    elif text.startswith("/") and not text.startswith("//"):
        spec = f"/{text}/**"
    else:
        raise loops.LoopError("The proposer's folder is not a plain local path.")
    if len(spec) > 200:
        raise loops.LoopError("The proposer's folder is too long for a permission rule.")
    return spec


def worktree_read_rules(worktree: Path | str) -> tuple[str, ...]:
    spec = worktree_spec(worktree)
    return tuple(f"{tool}({spec})" for tool in loops.READ_TOOLS)


def runtime_denies(loop_repo: Path, store_dir: Path) -> list[str]:
    """The proposer's deny rules known only at run time: C4's (every immutable/ and data/private/, the loop repo and its
    .git, the collector's store folder). The home, MissionControl and dashboard denies of the first round are gone: with
    reads allowed only inside the worktree they were redundant (dontAsk refuses everything else)."""
    return list(dict.fromkeys(loops.proposer_denies(loop_repo, store_dir)))


def model_env(base: Mapping, temp: Path, marker: str | None) -> dict:
    """The eval child's `model` environment (plan 3.2, the brief item 4): the sandbox allowlist (system folders only on
    PATH, its own TEMP and app-data folders, no MC_* or user variables) plus the REAL USERPROFILE (and HOME), which the
    Claude CLI needs for its sign-in, plus the loop marker. Nothing else of the collector's environment."""
    root = base.get("SystemRoot") or base.get("SYSTEMROOT") or r"C:\Windows"
    home = base.get("USERPROFILE") or str(Path.home())
    env = {
        "PATH": f"{root}\\System32;{root};{root}\\System32\\Wbem", "SYSTEMROOT": root, "WINDIR": root,
        "ComSpec": base.get("ComSpec") or f"{root}\\System32\\cmd.exe", "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "SystemDrive": (base.get("SystemDrive") or root[:2]), "USERPROFILE": home, "HOME": home,
        "TEMP": str(temp / "temp"), "TMP": str(temp / "temp"), "LOCALAPPDATA": str(temp / "local"),
        "APPDATA": str(temp / "roaming"), "NoDefaultCurrentDirectoryInExePath": "1", "CI": "1",
        "USERNAME": stage_checks.CHILD_USERNAME, "PYTHONUTF8": "1",
    }
    if marker is not None:
        env[MARKER_ENV] = marker
    return env


def python_has_pytest(python: str) -> bool:
    """The eval needs an interpreter with pytest (C7a): `python -I -c "import pytest"` exits 0. Never raises."""
    try:
        done = subprocess.run([python, "-I", "-c", "import pytest"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=60, check=False,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def dashboard_python(root: Path) -> str | None:
    """The dashboard's venv interpreter (<root>/.venv/Scripts/python.exe), which runs each eval with -I; None when there
    is none (a loop launch is then refused with NO_PYTEST)."""
    venv = Path(root) / ".venv" / "Scripts" / "python.exe"
    return str(venv) if venv.is_file() else None


def sweep_hidden(folders) -> int:
    """C7a: delete `mc-loop-hidden-*` leftovers (a hidden test's temp folders) in each folder. Names only are read; the
    folders go unread. Returns how many went."""
    gone = 0
    for folder in folders:
        try:
            entries = [e for e in os.scandir(folder) if e.name.startswith(HIDDEN_PREFIX)]
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    loops.remove_tree(Path(entry.path))
                else:
                    os.unlink(entry.path)
                gone += not os.path.lexists(entry.path)
            except OSError:
                continue
    return gone


@dataclass
class Live:
    job: Any
    process: Any = None


@dataclass
class PendingLaunch:
    launch_id: str
    nonce: str
    summary: str
    created_mono: float
    values: dict


@dataclass
class PendingCard:
    prepare_id: str
    nonce: str
    summary: str
    created_mono: float
    run_id: str
    card_id: str
    approved: bool
    target: str = ""  # 5.2 D3: the card version's id and the record's active commit, on the summary's fixed lines
    active_commit: str = ""


@dataclass
class PendingPromotion:
    """5.2 D3: a prepared go-live, revert or shadow start, waiting for its Hello (single use, PREPARE_TTL_S)."""
    prepare_id: str
    nonce: str
    summary: str
    created_mono: float
    purpose: str
    action: str
    repo_id: str
    target: str
    active_id: str | None
    active_commit: str
    values: dict


@dataclass
class PendingAB:
    """5.2 D5: a prepared A/B, waiting for its Hello (single use, PREPARE_TTL_S)."""
    prepare_id: str
    nonce: str
    summary: str
    created_mono: float
    repo_id: str
    a: str
    b: str
    split: str
    active_id: str | None
    active_commit: str
    plan: dict


class LoopRun:
    """One loop run: its runner, its children and what the wiring keeps about it (saved with the launcher's state)."""

    def __init__(self, meta: dict, runner: lr.LoopRunner, children: dict | None = None, *, restarted: bool = True):
        self.meta = meta
        self.runner = runner
        self.children: dict[str, dict] = children or {}
        self.live: dict[str, Live] = {}
        self.lock = threading.RLock()
        self.restarted = restarted  # False after a load, until restarted(alive) ran (contract 9)
        self.mono_mark: float | None = None  # 5.2 D8 (E-7): this process's monotonic time of its last tick (not saved)
        self.child_mono: dict[str, float] = {}  # 5.2 D8 (E-7): key -> a child's start on the monotonic clock (not saved)
        self.mono_done: float | None = None  # 5.2 D8 (E-7): the monotonic time its last tick's own work ended
        self.start_seq = 0  # 5.2 D8: its place among the runs this collector started (0: loaded; not saved)
        self.saved: dict = {}
        self.snapshot()

    @property
    def run_id(self) -> str:
        return self.meta["run_id"]

    def snapshot(self) -> None:
        self.saved = json.loads(json.dumps({**self.meta, "runner": self.runner.record(), "children": self.children},
                                           allow_nan=False))

    def busy(self) -> int:
        return sum(1 for c in list(self.children.values()) if c["status"] in LIVE_STATUSES)

    def stopped(self) -> bool:
        return self.runner.s["phase"] == "stopped"


META_KEYS = frozenset({"run_id", "repo_id", "repo_path", "repo_name", "pin", "pin_hash", "models", "template_version",
                       "loop_sha", "created_wall", "ref_mirror", "mirror_expect", "mirror_target", "diffs", "notes", "seq", "run_ended",
                       "alert", "events", "python", "cli", "start_ref", "start_commit", "start_ref_state",
                       "stale_cards",
                       "driver_sha256", "loop_version_id",  # 5.2 D1: computed at the run's start (absent before D1)
                       "history_wiped"})  # 5.2 FX1 (D9 chaos J): a wipe deleted its events: never re-sent at a start
CHILD_KEYS = frozenset({"key", "role", "launch_id", "status", "pid", "created", "started_wall", "worktree", "branch",
                        "split", "version", "commit", "repeat", "iteration", "killed", "end", "delivered", "ended_wall",
                        "out", "session_id"})
# C2b fix round H1: a proposer spawned by a collector whose job allows no breakaway (the logon task's) sits in that job;
# saved, so a collector that re-adopts it knows. A child saved before C2b loads without it (None: unknown).
IN_TASK_JOB = "in_task_job"
# 5.2 D4: an eval child that scores one of the loop's free checks names it (the grader's --ceiling NAME); None for every
# other child. A child saved before D4 loads without it (None).
CEILING_KEY = "ceiling"


class LoopWiring:
    """The adapter between LoopRunner and the launcher (one per launcher). Everything outside Python comes through the
    launcher (git, jobs, cli, presence, emit, clocks); `python`, `has_pytest`, `loop_git` and `temp_dirs` are set by the
    collector (tests: fakes)."""

    def __init__(self, launcher: "L.Launcher"):
        self.l = launcher
        self.python: str | None = None  # the dashboard's venv python (build_for_collector); None: loops are refused
        self.has_pytest: Callable[[str], bool] = python_has_pytest
        self.loop_git = loops.LoopGitRunner()
        self.temp_dirs: tuple = ()
        self.child_env_extra: dict = {}  # tests only (the fake model's switches); empty in the collector
        self._mu = threading.RLock()  # the runs dict and the wiring-level records
        self.runs: dict[str, LoopRun] = {}
        self.pins: dict[str, str] = {}  # repo id -> the last pin approved with Hello
        self.versions: dict[str, list] = {}  # repo id -> [{number, commit, tree_hash}] (approved and start versions)
        self.looks: dict[str, dict] = {}  # "<repo id>:<pin hash>" -> {train, dev, holdout} looks of earlier runs
        # 5.2 DF-A (security 2a): repo id -> the other ids of the same loop repo (a salt reset carried its counts and
        # history to the id its path has under the new salt); the look count is the largest over them (_ids_of)
        self.aliases: dict[str, list] = {}
        self._root_cache: dict[str, frozenset] = {}  # 5.2 DF-A (security 2b): launch repo path -> its root commits
        # 5.2 BR: key id -> one version's unseen scores from this collector's own grader run (unseen_entry), sealed with
        # the collector's salted hash; a later setup with the exact same key reuses them and takes no unseen look
        self.unseen_scores: dict[str, dict] = {}
        self._patches = PatchCache(MAX_PATCHES_CACHED)  # S5 item 2: (active commit, candidate commit) -> the card's diff
        # S5 start-from: per repo path, commit -> its harness/ git tree oid, the eval baseline its loop.json names, and a
        # baseline commit's subject (commits never change, so these are cached; a failed read is not)
        self._oids: dict[str, dict[str, str | None]] = {}
        self._fresh: dict[str, dict] = {}  # 5.2 D3q: repo -> pin -> (shadow tree id, fresh days), each or None
        self._hashes: dict[str, dict[str, str | None]] = {}  # fix round L3: commit -> its harness version hash
        self._baselines: dict[str, dict[str, str | None]] = {}
        self._subjects: dict[str, dict[str, str | None]] = {}
        self._pending: dict[str, PendingLaunch] = {}
        self._cards: dict[str, PendingCard] = {}
        self._promotions: dict[str, PendingPromotion] = {}  # 5.2 D3: prepared go-lives, reverts and shadow starts
        self._shadows: dict[str, dict] = {}  # 5.2 D3: repo id -> its running shadow (one per repo; memory only: a
        # restart kills its eval, and the record's shadow line is then ended as failed)
        self._specs: dict[tuple, Any] = {}  # (repo id, pin) -> its loop spec (a commit's loop.json never changes)
        self._ab_pending: dict[str, PendingAB] = {}  # 5.2 D5: prepared A/B comparisons
        self._abs: dict[str, dict] = {}  # 5.2 D5: repo id -> its running A/B (one per repo; memory only, as a shadow)
        # 5.2 D6 review 2: run slots a shadow's or A/B's eval holds while it is being started (checked and taken under the
        # launcher's lock, like a run's starting child), so a launch in that window can't take the same slot
        self._side_reserved = 0
        # D5 fix round L2: repo id -> {ab_id, spent, looks} of its running A/B, saved after each eval starts and ends, so
        # a leftover A/B ended at the next start records what it really spent and looked at (not its start numbers)
        self.ab_progress: dict[str, dict] = {}
        self.counts = {"spawned": 0, "refused": 0, "ended": 0, "lost": 0, "replayed": 0, "mirror_differs": 0,
                       "event_errors": 0, "markers_filed": 0, "markers_ignored": 0, "processes_filed": 0,
                       "template_changed": 0, "refused_restart": 0, "start_ref_differs": 0,
                       "refused_unsaved": 0,  # 5.2 FX1 (D9 chaos D): a start refused because its record didn't save
                       "ends_resent": 0,  # 5.2 FX1 (D9 chaos J): ended runs' events sent again at a start
                       "start_ref_unchecked": 0, "lineage_errors": 0, "lineage_refused": 0, "lineage_archived": 0,
                       "lineage_migrated": 0,
                       # 5.2 D8: a "starting" child found never spawned at a restart; tick gaps not counted as run time
                       # (a sleeping PC); candidate refs pruned, kept as protected, and prune passes that failed
                       "never_started": 0, "elapsed_gaps": 0, "refs_pruned": 0, "refs_protected": 0,
                       "prune_errors": 0,
                       "shadows_started": 0, "shadows_ended": 0, "shadow_evals": 0,  # 5.2 D3
                       "abs_started": 0, "abs_ended": 0, "ab_evals": 0,  # 5.2 D5
                       "dataset_changes": 0,  # 5.2 D6: dataset lines written
                       "unseen_stored": 0, "unseen_dropped": 0}  # 5.2 BR: scores stored; saved ones refused at a load
        # 5.2 D1: repo id -> its lineage Store (read once); the repos whose file was refused (never written to), and
        # those whose history missed a write in this collector's life ("history incomplete"); lineage_cap None: lineage's
        self._lineage: dict[str, lineage.Store] = {}
        self._lineage_refused: set[str] = set()
        self._lineage_incomplete: set[str] = set()
        # fix round 3: None until decided; True once the .migrated marker exists (lines may be written); False when this
        # collector's migration failed (every line is held until a later start migrates)
        self._lineage_ready: bool | None = None
        # fix round 2: repo id -> {seq, last_hash, max_number} of its file as this collector last wrote it (saved in the
        # state file: a file behind it is "history incomplete", and numbering never goes below its max_number)
        self._lineage_heads: dict[str, dict] = {}
        self._lineage_mu = threading.RLock()
        # 5.2 D8: one lock per loop repo for what must not interleave on it: a new run's start (commit), a card's decision
        # (card_commit) and the candidate ref prune. Lock order: a run's lock, then a repo's, then the launcher's, then
        # _lineage_mu, then _mu (FX1 fix round S5: _hygiene takes _mu under _lineage_mu, and nothing takes them the other
        # way round); a repo's lock is never taken while one of those (or another repo's) is held
        self._repo_locks: dict[str, threading.RLock] = {}
        self._repo_locks_mu = threading.Lock()  # (only around the dict: nothing else is taken while it is held)
        self._prune_due: set[str] = set()  # repo ids whose candidate refs are pruned at the next safe moment (tick)
        self._tick_start: float | None = None  # D8 fix round 3: the monotonic start of the tick in progress
        self._tick_end: float | None = None  # and the end of the last whole tick (all runs, the stopped ones, the prune)
        self._start_seq = 0  # runs started by this collector, in order (LoopRun.start_seq; loaded runs are 0)
        self.lineage_cap: int | None = None

    # --- persistence --------------------------------------------------------------------------------------------------------
    def dump(self) -> dict:
        with self._mu:
            runs = sorted(self.runs.values(), key=lambda r: (not r.stopped(), r.meta.get("created_wall", 0.0)))
            if len(runs) > MAX_RUNS_KEPT:
                # C9 fix round E-4: never a run that still owes a child's end or holds a waiting card. Read without its
                # lock (the launcher's lock is held: the order is run lock, then launcher lock), which is safe: a stopped
                # run starts nothing and makes no card, so once neither is true it stays so.
                # A card marked stale (a newer run started on its repo) can never be decided again, so it holds nothing.
                # FX1 fix round (S3): nor one whose end is not handled yet (its unseen looks are not in `looks` until
                # then: pruning it would drop them from the pin's count)
                for run in self._prunable(runs)[:len(runs) - MAX_RUNS_KEPT]:
                    self._prune_run(run)
            heads = {k: dict(v) for k, v in list(self._lineage_heads.items())}  # (a copy; the lineage lock is not taken)
            return {"format": STATE_FORMAT, "pins": dict(self.pins), "versions": json.loads(json.dumps(self.versions)),
                    "looks": json.loads(json.dumps(self.looks)), "runs": [r.saved for r in self.runs.values()],
                    "ab_progress": json.loads(json.dumps(self.ab_progress)),  # D5 fix round L2
                    "unseen_scores": json.loads(json.dumps(self.unseen_scores)),  # 5.2 BR
                    "aliases": {k: list(v) for k, v in self.aliases.items()},  # 5.2 DF-A
                    "lineage_heads": heads}

    @staticmethod
    def _prunable(runs: list) -> list:
        """The runs that may leave the state file, in the given order (oldest first by the callers): ended (their looks
        are in `looks`), stopped, not busy, and holding no card that can still be decided."""
        prunable = [r for r in runs if r.meta.get("run_ended")
                    and r.stopped() and not r.busy() and (r.runner.pending_card() is None or (
                    r.runner.pending_card()["id"] in (r.meta.get("stale_cards") or [])))]
        return prunable

    def _prune_run(self, run: "LoopRun") -> None:
        self.runs.pop(run.run_id, None)
        remove_folder_in(self.l.folder / LOOPS_DIR, run.run_id)  # S-1: its notes and leftovers go too

    def prune_oldest(self) -> bool:
        """5.2 DF-A (security 1): one more kept run leaves the state file (the oldest prunable one), so the file fits
        under its load limit; False when none may go. The launcher's _save_state calls it (its lock held)."""
        with self._mu:
            runs = sorted(self.runs.values(), key=lambda r: (not r.stopped(), r.meta.get("created_wall", 0.0)))
            prunable = self._prunable(runs)
            if not prunable:
                return False
            self._prune_run(prunable[0])
            return True

    def load(self, doc) -> None:
        """The state file's `loops` part (strict per run: a run whose record does not load is left out)."""
        if not isinstance(doc, dict) or doc.get("format") != STATE_FORMAT:
            return
        with self._mu:
            pins = doc.get("pins")
            if isinstance(pins, dict):
                self.pins = {k: v for k, v in pins.items() if agents_hash(k) and isinstance(v, str)
                             and L.COMMIT_RX.fullmatch(v)}
            versions = doc.get("versions")
            if isinstance(versions, dict):
                self.versions = {k: [dict(number=v["number"], commit=v["commit"], tree_hash=v["tree_hash"])
                                     for v in vs if _version_ok(v)][:1000]
                                 for k, vs in versions.items() if agents_hash(k) and isinstance(vs, list)}
            looks = doc.get("looks")
            if isinstance(looks, dict):  # 5.2 DF-A: a malformed count is clamped, never a reason to drop the entry
                self.looks = {k: {s: _clamped_look(v.get(s, 0) if isinstance(v, dict) else None, s)
                                  for s in loops.SPLITS} for k, v in looks.items() if isinstance(k, str)}
                if any(not isinstance(v, dict) or not _look_number(v.get("holdout", 0)) or v.get("holdout", 0) < 0
                       for v in looks.values()):  # (fix round nit: a negative unseen count is damage too)
                    self.l.state_unreadable = True  # (review 4, 5: damage, said as such; the count still fails closed)
            elif looks is not None:
                self.l.state_unreadable = True
            aliases = doc.get("aliases")  # 5.2 DF-A (absent before DF-A: no salt reset carried anything)
            if isinstance(aliases, dict):
                self.aliases = {k: _linked_ids(k, v)
                                for k, v in list(aliases.items())[:MAX_ALIAS_REPOS]
                                if agents_hash(k) and isinstance(v, list)}
            progress = doc.get("ab_progress")
            if isinstance(progress, dict):
                self.ab_progress = {k: {"ab_id": v["ab_id"], "spent": float(v["spent"]), "looks": v["looks"]}
                                    for k, v in progress.items() if agents_hash(k) and _ab_progress_ok(v)}
            stored = doc.get("unseen_scores")  # 5.2 BR: absent before BR (nothing to reuse: every setup scores)
            if isinstance(stored, dict):
                kept = {k: v for k, v in list(stored.items())[-MAX_UNSEEN_SCORES:] if self._unseen_ok(k, v)}
                _trim_unseen(kept)  # fix round 1: within the size budget too (the oldest go first)
                self.counts["unseen_dropped"] += len(stored) - len(kept)
                self.unseen_scores = kept
            for item in doc.get("runs", []) if isinstance(doc.get("runs"), list) else []:
                run = _run_from(item)
                if run is not None:
                    self.runs[run.run_id] = run
            runs = sorted(self.runs.values(), key=lambda r: float(r.meta.get("created_wall") or 0.0))
        heads = doc.get("lineage_heads")
        with self._lineage_mu:
            self._lineage_heads = {k: dict(v) for k, v in heads.items() if _head_ok(k, v)} \
                if isinstance(heads, dict) else {}
        self._lineage_ensure(doc)
        for run in runs:  # D1 review 8: a run saved before D1 gets its id once, by the migration's rule (one id per run)
            if "loop_version_id" not in run.meta:
                driver = self._driver_sha(Path(run.meta["repo_path"]), run.runner.s["run"]["start"]["commit"])
                run.meta["driver_sha256"] = driver
                run.meta["loop_version_id"] = lineage.loop_version_id(
                    lineage.lv_fields(run.meta, run.runner.s["run"], driver))
                run.snapshot()
        for run in runs:  # 5.2 D1: a write a crash or a failure left out is made now (oldest first: the active rule)
            self._lineage_sync(run)

    def _save(self, run: LoopRun | None) -> None:
        """Write the launcher's state file with every run's record (contract: after every runner call; write-ahead).
        5.2 D1: then the run's lineage (after the state: a crash between the two is repaired by the next sync)."""
        if run is not None:
            run.snapshot()
        with self.l._lock:
            self.l._save_state()
        if run is not None:
            self._lineage_sync(run)

    def _roots(self, path: str) -> frozenset:
        """5.2 DF-A (security 2b): the root commits of a launch repo's HEAD (empty when git can't say; not cached then).
        A root commit never changes, so a found set is kept per path."""
        cached = self._root_cache.get(path)
        if cached is not None:
            return cached
        try:
            done = self.l.git(Path(path), ["rev-list", "--max-parents=0", "HEAD", "--"])
        except Exception:  # noqa: BLE001 - a git that can't run: nothing is said (the line is a note, never a gate)
            return frozenset()
        if getattr(done, "code", 1) != 0:
            return frozenset()
        roots = frozenset(x for x in done.out.decode("ascii", "replace").split() if L.COMMIT_RX.fullmatch(x))
        if roots:
            self._root_cache[path] = roots
        return roots

    def _also_registered(self, repo, settings) -> bool:
        """5.2 DF-A (security 2b): another registered launch repo shares a root commit with this one (a second path or
        clone of the same loop repo, whose unseen looks are counted under its own id). Said, not blocked (a full
        intrinsic key is a 5.3 item)."""
        mine = self._roots(repo.path)
        return bool(mine) and any(mine & self._roots(r.path) for r in settings.repos if r.id != repo.id)

    def _require_state(self) -> None:
        """5.2 DF-A (security 1): a loop launch, shadow test or A/B never starts while the launcher's state file exists
        but could not be read (its look counts are unknown, and it is not written over until it is repaired)."""
        if getattr(self.l, "state_unreadable", False):
            raise WiringError(503, "state unreadable", STATE_UNREADABLE)

    def _history_refused(self, repo_id: str) -> bool:
        """5.2 DF-A fix round (S2): the repo's history file exists but could not be read (refused), so the record's
        floor under its look count is unknown."""
        if not lineage.file_stem(repo_id):
            return False
        with self._lineage_mu:
            self._lineage_store(repo_id)
            return self._history_id(repo_id) in self._lineage_refused

    def _require_history(self, repo_id: str) -> None:
        """5.2 DF-A fix round (S2): no loop launch on a repo whose history file could not be read."""
        if self._history_refused(repo_id):
            raise WiringError(503, "history unreadable", HISTORY_UNREADABLE)

    def _repo_lock(self, repo_id: str) -> threading.RLock:
        """5.2 D8: the loop repo's lock (made on first use; see __init__ for the order)."""
        with self._repo_locks_mu:
            lock = self._repo_locks.get(repo_id)
            if lock is None:
                lock = self._repo_locks[repo_id] = threading.RLock()
            return lock

    # --- the lasting lineage (5.2 D1) -------------------------------------------------------------------------------------
    def _lineage_dir(self) -> Path:
        return self.l.folder / LOOPS_DIR / LINEAGE_DIR

    def _history_id(self, repo_id: str) -> str:
        """5.2 DF-A fix round (M2): the id whose history file holds this loop repo's lineage. A salt reset links the
        repo's ids (`aliases`) and copies nothing, so one repo has one history: its own file when it has one, else the
        first linked id's file, else its own id (the first write then makes the file every linked id finds). Never
        takes _mu (the lineage code calls it with either lock held): the alias list is read as one value."""
        others = tuple(self.aliases.get(repo_id, ())) if isinstance(repo_id, str) else ()
        if not others:
            return repo_id
        for i in (repo_id, *others):
            stem = lineage.file_stem(i)
            if stem is not None and os.path.lexists(self._lineage_dir() / f"{stem}.jsonl"):
                return i
        return repo_id

    def _lineage_path(self, repo_id: str, suffix: str = ".jsonl") -> Path | None:
        repo_id = self._history_id(repo_id)  # 5.2 DF-A fix round (M2): a linked id's history
        stem = lineage.file_stem(repo_id)
        return None if stem is None else self._lineage_dir() / f"{stem}{suffix}"

    def _lineage_store(self, repo_id: str) -> lineage.Store | None:
        """The repo's store, read once (None: the migration is not done, or its file was refused, so it is never written
        to: nothing is rewritten). A torn last line is taken off (the bytes as found kept as <id>.torn; fix round 4); a
        file behind the head the state file holds is read but marked "history incomplete" (fix round 2)."""
        repo_id = self._history_id(repo_id)  # 5.2 DF-A fix round (M2): one store per history file
        with self._lineage_mu:
            if not self._lineage_ensure(None) or repo_id in self._lineage_refused:
                return None
            store = self._lineage.get(repo_id)
            if store is not None:
                return store
            path = self._lineage_path(repo_id)
            if path is None:
                return None
            try:
                raw = _read_private(path, lineage.MAX_FILE_BYTES, self.l.check)
                body, torn = lineage.split_torn(raw) if raw is not None else (b"", False)
                store = lineage.fold(body) if raw is not None else lineage.Store()
                if torn:  # the bytes as found are kept, then the file is the whole lines only (atomic)
                    torn_copy = self._torn_copy_path(repo_id)  # 5.2 FX1 (D9 E-L5): never over an earlier copy
                    if torn_copy is not None:
                        self._lineage_write_new(torn_copy, raw)
                    L.agents_settings._write(path, body, harden=self.l.harden, check=self.l.check)
                    self._mark_incomplete(repo_id)
                    logger.warning("loop lineage: a history file ended in a cut line; the whole lines were kept")
            except (OSError, lineage.LineageError, winsec.NotPrivate, winsec.SecurityError):
                self._lineage_refused.add(repo_id)
                self.counts["lineage_refused"] += 1
                logger.warning("loop lineage: a repository's history file could not be read; it is left as it is")
                return None
            head = self._lineage_heads.get(repo_id)
            if head is not None and head["seq"] > 0 and (
                    store.seq < head["seq"] or store.hashes[head["seq"] - 1] != head["last_hash"]):
                self._mark_incomplete(repo_id)  # behind (cut at a line, an older copy) or another history
                logger.warning("loop lineage: a history file is behind what this dashboard wrote (history incomplete)")
            self._lineage[repo_id] = store
            return store

    def _torn_copy_path(self, repo_id: str) -> Path | None:
        """5.2 FX1 (D9 E-L5): where a torn file's bytes as found are kept: <id>.torn the first time, then <id>.2.torn up to
        <id>.<MAX_TORN_COPIES>.torn, so a second cut never replaces the first one's evidence. None once every one is
        taken (the earliest copies are kept; "history incomplete" is shown either way)."""
        for n in range(1, MAX_TORN_COPIES + 1):
            path = self._lineage_path(repo_id, TORN_SUFFIX if n == 1 else f".{n}{TORN_SUFFIX}")
            if path is not None and not os.path.lexists(path):
                return path
        return None

    def _lineage_head(self, repo_id: str, store: lineage.Store) -> None:
        """(the lineage lock held) The repo's head after a write: saved with the next state save."""
        repo_id = self._history_id(repo_id)
        self._lineage_heads[repo_id] = {"seq": store.seq, "last_hash": store.last_hash,
                                        "max_number": store.max_number()}

    def _mark_incomplete(self, repo_id: str) -> None:
        """(the lineage lock held) "History incomplete", kept across restarts in <id>.incomplete."""
        repo_id = self._history_id(repo_id)
        self._lineage_incomplete.add(repo_id)
        path = self._lineage_path(repo_id, INCOMPLETE_SUFFIX)
        try:
            if path is not None and not os.path.lexists(path):
                self._lineage_write_new(path, b"1\n")
        except Exception:  # noqa: BLE001 - the flag in memory stays
            logger.warning("loop lineage: the history-incomplete marker could not be written")

    def _number_floor(self, repo_id: str) -> int | None:
        """The repo's next version number: past both the lineage's numbers and the head the state file keeps (fix round
        2: unique even when the file cannot be read). None when neither is known (the run numbers from its known
        versions, as before D1)."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id)
            head = self._lineage_heads.get(self._history_id(repo_id))
            floors = [*([store.next_number()] if store is not None else []),
                      *([head["max_number"] + 1] if head is not None else [])]
            return max(floors) if floors else None

    def _lineage_numbers_of(self, repo_id: str, tree_hash: str | None) -> list[int]:
        """The numbers lineage entries with this harness tree were first given (a start keeps a known tree's number)."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id)
            if store is None or tree_hash is None:
                return []
            return [min(a["number"] for a in e["appearances"]) for e in store.entries.values()
                    if e["rules_id"] == tree_hash and e["appearances"]]

    def _lineage_write_new(self, path: Path, data: bytes) -> None:
        """A new private file (atomic, hardened like the state file); refuses to replace a link."""
        self.l.ensure_folder()
        top = self.l.folder / LOOPS_DIR
        top.mkdir(exist_ok=True)
        folder = top / LINEAGE_DIR
        folder.mkdir(exist_ok=True)
        if _is_link(folder) or os.path.lexists(path) and _is_link(path):
            raise OSError("a link where the lineage goes")
        L.agents_settings._write(path, data, harden=self.l.harden, check=self.l.check)

    def _lineage_append(self, path: Path, data: bytes) -> None:
        if not os.path.lexists(path):
            self._lineage_write_new(path, data)
            return
        if _is_link(path) or not path.is_file():
            raise OSError("the lineage file is not a plain file")
        with open(path, "ab") as handle:
            size = handle.seek(0, os.SEEK_END)
            try:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:  # D1 review 4: a part-written append is cut back, so the next sync's lines chain on
                try:
                    handle.truncate(size)
                    handle.flush()
                    os.fsync(handle.fileno())
                except OSError:
                    pass
                raise

    def _lineage_sync(self, run: LoopRun) -> None:
        """Bring the run's repo's lineage up to the run's record. Never raises: a failure is counted, logged without
        content and shown as "history incomplete"; the run goes on, and the next save plans the same lines again."""
        repo_id = run.meta.get("repo_id")
        with self._lineage_mu:
            try:
                store = self._lineage_store(repo_id)
                if store is None:
                    return
                now = self._now()
                events = lineage.plan_sync(store, run.meta, run.runner.s, now)
                # 5.2 D4: the free checks' results and each new piece of advice (once per change, not per poll)
                events += lineage.plan_outer(store, run.run_id, run.meta["pin_hash"], run.runner.s["ceilings"],
                                             lr.advice_of(run.runner) + self._worn(run, store), now)
                if not events:
                    return
                data, seq, last = lineage.to_append(store, events)
                self._lineage_append(self._lineage_path(repo_id), data)
                lineage.advance(store, events, seq, last)
                self._lineage_head(repo_id, store)
            except Exception:  # noqa: BLE001 - the history must never break a run
                self.counts["lineage_errors"] += 1
                self._mark_incomplete(repo_id)  # fix round 10: only a failed append marks it
                self._lineage.pop(self._history_id(repo_id), None)  # review 4: the next sync reads the file again (what landed)
                logger.warning("loop lineage: a history write failed; the loop goes on (history incomplete)")
                return
            try:
                archived = self._lineage_cap(repo_id, store)
            except Exception:  # noqa: BLE001 - a compaction that failed loses nothing (the archive goes first)
                self.counts["lineage_errors"] += 1
                self._lineage.pop(self._history_id(repo_id), None)
                logger.warning("loop lineage: archiving old history failed; it is tried again on the next write")
                return
        if archived:
            self._save_head_now()

    def _lineage_looks(self, run: LoopRun, looks: int) -> None:
        """5.2 DF-A fix round (M1): a `looks` line with the pin's whole unseen count, ahead of an unseen scoring, when
        it passes what the record already proves; so the record's floor holds looks no card carries. Never raises (as
        _lineage_sync): a failure is counted and shown as "history incomplete", and the state still counts the look."""
        repo_id, pin_hash = run.meta.get("repo_id"), run.meta.get("pin_hash")
        looks = min(lr.MAX_LOOKS, int(looks))
        with self._lineage_mu:
            try:
                store = self._lineage_store(repo_id)
                if store is None or looks < 1 or lineage.record_looks(store, pin_hash) >= looks:
                    return
                events = [("looks", self._now(), {"run_id": run.run_id, "pin_hash": pin_hash, "looks": looks})]
                data, seq, last = lineage.to_append(store, events)
                self._lineage_append(self._lineage_path(repo_id), data)
                lineage.advance(store, events, seq, last)
                self._lineage_head(repo_id, store)
            except Exception:  # noqa: BLE001 - the history must never break a run
                self.counts["lineage_errors"] += 1
                self._mark_incomplete(repo_id)
                self._lineage.pop(self._history_id(repo_id), None)
                logger.warning("loop lineage: a look count could not be written; the loop goes on (history incomplete)")

    def _save_head_now(self) -> None:
        """5.2 FX1 (D9 E-M1, the reviewer's option a): a compaction rewrote the live file from seq 1, so the head the state
        file holds (saved BEFORE each sync) is now ahead of it. The state is saved at once, so a stop before the next save
        never reads as "a history file is behind what this dashboard wrote" (history incomplete for good). Taken after
        the lineage lock is let go (the order is the run's lock, the launcher's lock, _lineage_mu, then _mu: FX1 fix
        round S5). A save that fails is
        logged and left to the next save, as before."""
        try:
            with self.l._lock:
                self.l._save_state()
        except Exception:  # noqa: BLE001 - never breaks the run; the next save writes the head
            self.counts["lineage_errors"] += 1
            logger.warning("loop lineage: the state could not be saved after archiving; the next save writes it")

    def _lineage_protected(self, repo_id: str) -> set[str]:
        """Ids the cap never archives: every version of every run the state still keeps on the repo (a live run, a
        waiting card, and D1 review 1: a kept stopped run too, whose next sync would otherwise write an archived
        version back into the live file). Only versions of pruned runs (and the versions list) can be archived."""
        out: set[str] = set()
        with self._mu:  # (5.2 DF-A fix round M2: the runs under every linked id share the history)
            ids = {repo_id, *self.aliases.get(repo_id, ())}
            runs = [r for r in self.runs.values() if r.meta.get("repo_id") in ids]
        for run in runs:  # (read without the run's lock, as dump() does; a copy of each list)
            for v in list(run.runner.s["versions"].values()):
                out.add(lineage.version_id(v["commit"], v["tree_hash"]))
        return out

    def _lineage_cap(self, repo_id: str, store: lineage.Store) -> bool:
        """(the lineage lock held) Past the cap, the oldest rejected entries (then retired) move to a new archive file;
        the live file is replaced by one that names each archive and its count. True when it archived (the live file was
        rewritten: the caller saves the head at once, FX1)."""
        repo_id = self._history_id(repo_id)  # 5.2 DF-A fix round (M2)
        cap = lineage.MAX_ENTRIES if self.lineage_cap is None else self.lineage_cap
        if len(store.entries) <= cap:
            return False
        ids = lineage.archive_plan(store, self._lineage_protected(repo_id), cap, int(cap * lineage.LOW_WATER))
        if not ids:
            return False
        stem = lineage.file_stem(repo_id)
        name = f"{stem}.archive-{len(store.archives) + 1}.jsonl"
        archive, live = lineage.compact(store, ids, name, self._now())
        # the archive first: a crash here loses nothing. D1 review 3: a file of that name is one the live file does not
        # name (a compaction cut short before the live file was replaced): it is replaced (atomically), not a jam
        self._lineage_write_new(self._lineage_dir() / name, archive)
        L.agents_settings._write(self._lineage_path(repo_id), live, harden=self.l.harden, check=self.l.check)
        self._lineage[repo_id] = lineage.fold(live)
        self._lineage_head(repo_id, self._lineage[repo_id])
        self.counts["lineage_archived"] += len(ids)
        return True

    def _lineage_ensure(self, doc) -> bool:
        """Fix round 3: whether lineage lines may be written. The `lineage/.migrated` marker, written last, says the
        one-time migration is done; without it the migration runs once per collector (from `doc`, the state's `loops`
        part, at load; None: nothing to migrate) and every line is held until it succeeds (a later start tries again)."""
        with self._lineage_mu:
            if self._lineage_ready is None:
                try:
                    self._lineage_ready = os.path.isfile(self._lineage_dir() / MIGRATED_MARKER) or None
                except OSError:
                    self._lineage_ready = None
                if self._lineage_ready is None:
                    self._lineage_ready = self._lineage_migrate(doc)
            return self._lineage_ready

    def _lineage_migrate(self, doc) -> bool:
        """5.2 D1: the one-time migration (the lineage lock held; True when done). What a killed attempt left (any
        .jsonl, .migrated.json, .torn or .incomplete: nothing else writes before the marker) goes first; a file that will
        not go, or a folder that cannot be listed, stops it. Then the state file is copied to launches.json.pre-lineage
        (kept), each repo's file is written from lineage.migrate() with a <id>.migrated.json of counts beside it, and
        the marker last. All or nothing: on a failure what this attempt wrote goes. Never raises."""
        has_loops = isinstance(doc, dict) and doc.get("format") == STATE_FORMAT and bool(doc.get("runs") or
                                                                                         doc.get("versions"))
        written: list[Path] = []
        try:
            self.l.ensure_folder()
            top = self.l.folder / LOOPS_DIR
            top.mkdir(exist_ok=True)
            folder = top / LINEAGE_DIR
            folder.mkdir(exist_ok=True)
            if _is_link(folder):
                raise OSError("a link where the lineage goes")
            with os.scandir(folder) as names:
                leftovers = [folder / e.name for e in names if e.name.endswith(LEFTOVER_SUFFIXES)]
            for path in leftovers:
                if _is_link(path) or not path.is_file():
                    raise OSError("not a plain file")
                os.remove(path)
            events, report = {}, {}
            if has_loops:
                state_path = self.l._state_path()
                copy = state_path.with_name(state_path.name + PRE_LINEAGE_SUFFIX)
                if os.path.isfile(state_path) and not os.path.lexists(copy):
                    raw = _read_private(state_path, STATE_MAX_BYTES, self.l.check)
                    if raw is not None:
                        L.agents_settings._write(copy, raw, harden=self.l.harden, check=self.l.check)
                with self._mu:
                    kept = list(self.runs.values())
                driver = {run.run_id: self._driver_sha(Path(run.meta["repo_path"]),
                                                       run.runner.s["run"]["start"]["commit"]) for run in kept}
                events, report = lineage.migrate(doc, self._now(), driver,
                                                 load_runner=lambda r: lr.LoopRunner.load(r).s)
            everything = {k: int(v) for k, v in sorted(report.items())}
            stores = {}
            for repo_id, evs in events.items():
                data, _seq, _last = lineage.encode_events(evs)
                stores[repo_id] = lineage.fold(data)
                written.append(self._lineage_path(repo_id, MIGRATED_SUFFIX))
                self._lineage_write_new(written[-1], json.dumps(
                    {"format": lineage.FORMAT, "repo": lineage.store_counts(stores[repo_id]), "all": everything},
                    sort_keys=True, indent=1).encode("ascii"))
                written.append(self._lineage_path(repo_id))
                self._lineage_write_new(written[-1], data)
            self._lineage_write_new(folder / MIGRATED_MARKER, json.dumps(  # last: it says the migration is done
                {"format": lineage.FORMAT, "repos": len(events), "all": everything}, sort_keys=True).encode("ascii"))
        except Exception:  # noqa: BLE001 - a failed migration never stops the collector
            for path in written:  # all or nothing: what this attempt wrote goes, so the next start migrates again
                try:
                    if os.path.isfile(path) and not _is_link(path):
                        os.remove(path)
                except OSError:
                    pass
            self.counts["lineage_errors"] += 1
            if isinstance(doc, dict):
                for repo_id in (doc.get("versions") or {}) if isinstance(doc.get("versions"), dict) else ():
                    self._lineage_incomplete.add(repo_id)
                for item in doc.get("runs") or [] if isinstance(doc.get("runs"), list) else []:
                    if isinstance(item, dict) and isinstance(item.get("repo_id"), str):
                        self._lineage_incomplete.add(item["repo_id"])
            logger.warning("loop lineage: the one-time migration failed (history held until the next start)")
            return False
        self._lineage.update(stores)
        for repo_id, store in stores.items():
            self._lineage_head(repo_id, store)
        self.counts["lineage_migrated"] += len(events)
        return True

    def _driver_sha(self, repo: Path, commit: str) -> str | None:
        """sha256 of driver.md at `commit` as git holds it (the first MAX_DRIVER_BYTES; a commit without the
        file reads as empty, as the proposer's), from git objects (outside immutable/). None when git could not say."""
        try:
            if not L.COMMIT_RX.fullmatch(commit):
                return None
            listed = self.loop_git(repo, [*loops.GIT_GLOBAL, *NO_HOOKS, "ls-tree", "-z", "--full-tree", commit, "--",
                                          "driver.md"])
            if getattr(listed, "code", 1) != 0 or getattr(listed, "complete", True) is not True:
                return None
            out = listed.out or b""
            if not out:
                return hashlib.sha256(b"").hexdigest()
            meta_part = out.split(b"\t", 1)[0].split(b" ")
            if len(meta_part) != 3 or meta_part[1] != b"blob":
                return None
            blob = self.loop_git(repo, [*loops.GIT_GLOBAL, *NO_HOOKS, "cat-file", "blob", meta_part[2].decode("ascii")])
            if getattr(blob, "code", 1) != 0 or getattr(blob, "complete", True) is not True:
                return None
            return hashlib.sha256((blob.out or b"")[:MAX_DRIVER_BYTES]).hexdigest()
        except Exception:  # noqa: BLE001 - a git fake or failure: not recorded
            return None

    # --- what the launcher asks ---------------------------------------------------------------------------------------------
    def active_children(self) -> int:
        """The run slots loop children hold: each live child of a run, and (5.2 D6, D5 review L3) a running shadow's or
        A/B's eval, so the launcher's max_runs holds across runs, shadows and A/Bs."""
        with self._mu:
            runs = list(self.runs.values())
            side = sum(1 for sh in self._shadows.values() if sh.get("child") is not None) \
                + sum(1 for ab in self._abs.values() if ab.get("child") is not None)
            side += self._side_reserved
        return sum(r.busy() for r in runs) + side

    def running(self) -> list[LoopRun]:
        with self._mu:
            return [r for r in self.runs.values() if not r.stopped()]

    def restart_blockers(self) -> int:
        """(the launcher's lock held; no run lock taken) Fix round M-a: the loop children a collector restart would stop:
        every live eval (kill-on-close) and every proposer still starting (its spawn dies with the collector). A running
        proposer doesn't count: its named job outlives the collector and is re-adopted."""
        count = 0
        for run in list(self.runs.values()):
            for child in list(run.children.values()):
                if (child["role"] == "eval" and child["status"] in LIVE_STATUSES) or child["status"] == "starting":
                    count += 1
        count += sum(1 for sh in list(self._shadows.values()) if sh.get("child") is not None)  # 5.2 D3: kill-on-close
        count += sum(1 for ab in list(self._abs.values()) if ab.get("child") is not None)  # 5.2 D5: likewise
        return count

    def nested_count(self) -> int:
        """(the launcher's lock held; no run lock taken) C2b fix round H1: the running proposers started inside a job that
        allows no breakaway (restart_blockers leaves running proposers out: their named jobs outlive the collector). In the
        logon task's job they keep the task's instance Running after the collector exits, so a restart's /Run would be
        ignored. A proposer saved before C2b (unknown: None) counts too, in every collector (the safe side)."""
        count = 0
        for run in list(self.runs.values()):
            for child in list(run.children.values()):
                if child["role"] == "propose" and child["status"] == "running" and child.get(IN_TASK_JOB) is not False:
                    count += 1
        return count

    def _slots(self, _role: str) -> bool:
        with self.l._lock:
            return self.l.active_count() < self.l.settings().max_runs

    def _reserve_side(self) -> bool:
        """5.2 D6 review 2: a free run slot for a shadow's or A/B's eval, checked and taken under the launcher's lock;
        `_release_side` gives it back once the eval's child is set (it then holds the slot) or its start failed."""
        with self.l._lock:  # (an RLock: _slots takes it again)
            if not self._slots("eval"):
                return False
            with self._mu:
                self._side_reserved += 1
            return True

    def _release_side(self) -> None:
        with self._mu:
            self._side_reserved = max(0, self._side_reserved - 1)

    def _now(self) -> float:
        return float(self.l.wall())

    # --- the start of the collector (restarts) -------------------------------------------------------------------------------
    def start(self) -> None:
        """After the launcher's own start (outside its lock): for each loop that was running, the children re-adopted or
        their ends delivered (replay), then restarted(alive) (contract 6 and 9)."""
        with self._mu:
            every = list(self.runs.values())
        ended_before = {r.run_id for r in every if r.meta.get("run_ended")}  # 5.2 FX1 (chaos J): resent below
        for run in every:  # review M2: a ref move cut short by a crash between the save and the update-ref
            with run.lock:
                self._reconcile_mirror(run)
        for run in self.running():
            with run.lock:
                alive: set = set()
                for key, child in list(run.children.items()):
                    if child["status"] == "ended":
                        continue
                    # 5.2 D8: a child still "starting" is re-checked once. Its stdout file is made just before the spawn,
                    # so without it the spawn never happened: the runner asks again under the same key (nothing ran,
                    # nothing is lost or charged). With it, the child may have run, and is treated as one that ran.
                    ran = child["status"] != "starting" or self._may_have_run(run, child)
                    if not ran:
                        self._discard_child(run, child)
                        self.counts["never_started"] += 1
                        continue
                    if child["role"] == "propose" and self._adopt_proposer(run, child):
                        alive.add(child["launch_id"])
                        continue
                    if child["role"] == "propose":  # running, or starting after its spawn: its job was ended above
                        self._end_proposer(run, child, lost=True)  # its stdout says whether it finished
                    else:  # an eval (kill-on-close: it ended with the collector): lost, run again once by the runner
                        self._discard_child(run, child, ran=True)
                        self.counts["lost"] += 1
                for key, child in list(run.children.items()):  # contract 9: every end that arrived, before alive
                    if child.get("end") is not None and not child.get("delivered"):
                        self._deliver(run, child, replay=True)
                self._confirm_unreported_start(run)
                run.restarted = True
                commands = run.runner.restarted(alive, self._now(), self._slots)
                if self._check_start_ref(run, commands):  # S5: the run-scoped start ref, re-read and checked
                    self._run_commands(run, commands)
                self._after(run)
                self._save(run)
        self._resend_ends(ended_before)
        with self._mu:  # 5.2 D8 (E-9): each known loop repo's candidate refs, once per collector (at its first tick)
            self._prune_due.update(r.meta["repo_id"] for r in self.runs.values())
        try:  # 5.2 D3: a shadow the record says runs lost its eval with the last collector: it ends as failed
            self._end_leftover_shadows()
        except Exception:  # noqa: BLE001 - never stops the start; the view shows the shadow until a later start
            logger.warning("loop shadow: a shadow left by the last collector could not be ended yet")
        try:  # 5.2 D5: an A/B left running likewise
            self._end_leftover_abs()
        except Exception:  # noqa: BLE001 - never stops the start
            logger.warning("loop A/B: an A/B left by the last collector could not be ended yet")
        sweep_hidden([*self.temp_dirs, *(self._dir(r) / "temp" / "temp" for r in list(self.runs.values()))])
        for run in list(self.runs.values()):  # stray exports (and S-1: notes) of stopped runs (deleted unread)
            for name in ("exports", "out", "temp", "notes"):
                if run.stopped():
                    remove_folder_in(self._dir(run), name)
        self._sweep_orphans()

    def _resend_ends(self, before: set) -> None:
        """5.2 FX1 (D9 chaos J): at the collector's start, each kept run that ended has its run.started and run.ended sent
        again, as the launcher re-sends its records (second review L1): its first send is fire-and-forget, so a full store
        or a stop with it queued lost it, and the board showed the finished loop as working for good. The store keys
        events by native key (INSERT OR IGNORE), so a resend of a stored event changes nothing. A run whose history a wipe
        deleted is never re-sent (as the launcher's _wiped). The times are the run's own (its start, its stop). Only runs
        that had ended before this start (`before`): one this start stopped has just sent its own end."""
        with self._mu:
            ended = [r for r in self.runs.values() if r.run_id in before and r.meta.get("run_ended")
                     and not r.meta.get("history_wiped")]
        for run in ended:
            with run.lock:
                s = run.runner.s
                created = float(run.meta.get("created_wall") or s["run"]["started_at"])
                stopped = float(s["stopped_at"] if s["stopped_at"] is not None else created)
                outcome = self._run_outcome(run)
                took = int(max(0.0, stopped - created) * 1000)
                label = self._project_label(run)
                name = f"loop {run.runner.spec.name}"[:40]
            self.l._emit_built(lambda run=run, created=created, stopped=stopped, outcome=outcome, took=took,
                               label=label, name=name: [
                self._loop_event("run.started", run, f"loop:{run.run_id}:run.started",
                                 {"script_name": name, "project_label": label}, L.now_ts(created)),
                self._loop_event("run.ended", run, f"loop:{run.run_id}:run.ended",
                                 {"outcome": outcome, "duration_ms": took, "exit_reason": "finished"},
                                 L.now_ts(stopped))])
            self.counts["ends_resent"] += 1

    def forget_history(self) -> None:
        """5.2 FX1 (D9 chaos J): the store was wiped. Every loop run known now is never re-sent at a later start (the
        launcher's forget_history calls this, before its own save, which writes the mark). A live run's own later end
        is new history and is still sent once, as a live launch's is. Each run under its own lock (FX1 review 4: the
        runner is never recorded mid-tick)."""
        with self._mu:
            runs = list(self.runs.values())
        for run in runs:
            with run.lock:
                run.meta["history_wiped"] = True
                run.snapshot()

    def carry_salt(self, new_id_of: Callable[[str], str]) -> int:
        """5.2 DF-A (security 2a; fix round M2/S3): before a salt reset drops the old salt, every loop repo's id is
        linked to the id its path gets under the new salt (`new_id_of` is the new salt's hash; old id -> new id from the
        same path, as the launcher makes a repo id), so removing and adding the repo again later finds its history and
        counts. Nothing is copied: the history stays in its one file, which every linked id reads (`_history_id`), and
        the look count is the largest over the linked ids (`_ids_of`). The links are transitive and never drop a repo's
        first id. Two old ids that map to one new id (a repo removed and added again between two resets) just join one
        group. All or nothing: one state save; a failure restores memory and raises, so the caller refuses the wipe
        before anything changed. Returns how many repos were linked."""
        paths: dict[str, str] = {r.id: r.path for r in self.l.settings().repos}
        with self._mu:  # (a repo no longer listed still has its runs' path)
            for run in self.runs.values():
                rid, rpath = run.meta.get("repo_id"), run.meta.get("repo_path")
                if agents_hash(rid) and isinstance(rpath, str):
                    paths.setdefault(rid, rpath)
        pairs = {}
        for old, path in paths.items():
            new = new_id_of("launch-repo:" + L._norm_path(path))
            if not agents_hash(new):
                raise OSError("a new repo id is not a repo id")
            if new != old:
                pairs[old] = new
        if getattr(self.l, "state_unreadable", False):  # the counts it holds are unknown and it is never written over
            raise OSError("the loop state could not be read, so its counts can't be carried")
        with self.l._lock, self._lineage_mu, self._mu:  # (the documented order: launcher, lineage, runs)
            saved = (copy.deepcopy(self.pins), copy.deepcopy(self.versions), copy.deepcopy(self.aliases))
            try:
                for old, new in pairs.items():
                    if old in self.pins:
                        self.pins.setdefault(new, self.pins[old])
                    if old in self.versions:
                        self.versions.setdefault(new, json.loads(json.dumps(self.versions[old])))
                    group = [*self.aliases.get(old, []), old, *self.aliases.get(new, []), new]
                    for member in dict.fromkeys(group):
                        self.aliases[member] = _linked_ids(member, [*self.aliases.get(member, []), *group])
                self.l._save_state()
            except BaseException:
                self.pins, self.versions, self.aliases = saved
                raise
            for i in {*pairs, *pairs.values()}:  # (each id finds its history again through its links)
                self._lineage.pop(i, None)
        return len(pairs)

    def _sweep_orphans(self) -> int:
        """C9 fix round S-1: at the collector's start, the folder of every loop run the state no longer holds (a pruned
        run, a run whose record did not load) goes, unread: only run-id-named plain folders directly in the loops folder,
        never through a link. Returns how many went."""
        top = self.l.folder / LOOPS_DIR
        with self._mu:
            known = set(self.runs)
        try:
            names = [e.name for e in os.scandir(top)]
        except OSError:
            return 0
        gone = 0
        for name in names:
            if L.UUID_RX.fullmatch(name) and name not in known and remove_folder_in(top, name):
                gone += 1
        return gone

    def _confirm_unreported_start(self, run: LoopRun) -> None:
        """C9 fix round E-1 (the run's lock held, before restarted): an eval spawned and saved whose ChildStarted never
        reached the runner's saved record (the collector died between the spawn's save and the next one), and which the
        restart discarded (kill-on-close: it died with the collector). Its start is handed to the runner now, so
        restarted() finds that launch id not alive and treats it as lost (killed by key and id, its estimate charged, run
        again once, then a crash: plan 6.7), instead of sending the same key again to a child that will never end."""
        work = run.runner.s["work"]
        if work is None or work["op"] != "child" or not work["started"] or work["launch_id"] is not None:
            return
        child = run.children.get(work["key"])
        if child is None or child["status"] != "ended" or child.get("end") is not None:
            return
        run.runner.handle(lr.ChildStarted(work["key"], child["launch_id"]), self._now(), self._slots)
        run.snapshot()

    def _reconcile_mirror(self, run: LoopRun) -> None:
        target = run.meta.get("mirror_target")
        if target is None:
            return
        active = run.runner.s["active"]
        known = run.runner.s["versions"].get(str(active)) if isinstance(active, int) else None
        if not isinstance(target, str) or not L.COMMIT_RX.fullmatch(target) or known is None \
                or known.get("commit") != target:  # fix round L-b: only the active version's commit is ever mirrored
            run.meta["ref_mirror"] = "differs"
            self.counts["mirror_differs"] += 1
            run.meta.pop("mirror_target", None)
            self._save(run)
            return
        tip = self.loop_git(Path(run.meta["repo_path"]), ["rev-parse", "--verify", "--quiet", "--end-of-options",
                                                          ACTIVE_REF])
        now = tip.out.decode("ascii", "replace").strip() if getattr(tip, "code", 1) == 0 else ZERO_OID
        if now == target:  # it moved before the crash: the saved state catches up
            run.meta["mirror_expect"], run.meta["ref_mirror"] = target, "ok"
        elif now == (run.meta.get("mirror_expect") or ZERO_OID) and getattr(self.loop_git(
                Path(run.meta["repo_path"]), [*NO_HOOKS, "update-ref", "-m",
                                              "Mission Control: approved loop version", ACTIVE_REF, target, now]),
                "code", 1) == 0:  # it never moved: moved now, as it would have been
            run.meta["mirror_expect"], run.meta["ref_mirror"] = target, "ok"
        else:  # it moved elsewhere meanwhile: the state wins; the loop page says the branch differs
            run.meta["ref_mirror"] = "differs"
            self.counts["mirror_differs"] += 1
        run.meta.pop("mirror_target", None)
        self._save(run)

    def _adopt_proposer(self, run: LoopRun, child: dict) -> bool:
        jobs = self.l.jobs
        job = jobs.open(job_name(child["launch_id"]))
        if job is not None and child.get("pid") is not None and child.get("created") is not None \
                and jobs.in_job(child["pid"], child["created"], job):
            run.live[child["key"]] = Live(job, None)
            child["status"] = "running"
            return True
        if job is not None:
            jobs.terminate(job)  # whatever is in it is ended, never left running unwatched
            jobs.close(job)
        return False

    def close(self) -> None:
        """The collector stops: eval jobs end (kill-on-close anyway); proposer job handles are closed, not terminated."""
        for run in list(self.runs.values()):
            for key, live in list(run.live.items()):
                child = run.children.get(key)
                try:
                    if child is not None and child["role"] == "eval":
                        self.l.jobs.terminate(live.job)
                    self.l.jobs.close(live.job)
                except Exception:  # noqa: BLE001 - closing never fails the stop
                    pass
            run.live.clear()
        for sh in [*self._shadows.values(), *self._abs.values()]:  # 5.2 D3 (D5: and an A/B's): kill-on-close
            live = sh.get("live")
            if live is not None:
                try:
                    self.l.jobs.terminate(live.job)
                    self.l.jobs.close(live.job)
                except Exception:  # noqa: BLE001 - closing never fails the stop
                    pass

    # --- the tick -------------------------------------------------------------------------------------------------------------
    def tick(self) -> None:
        self._tick_start = float(self.l.mono())
        try:
            self._tick_all()
        finally:
            self._tick_end = float(self.l.mono())

    def _tick_all(self) -> None:
        for run in self.running():
            with run.lock:
                if not run.restarted:
                    continue
                self._count_elapsed(run)
                try:
                    self._tick_run(run)
                finally:
                    run.mono_done = float(self.l.mono())  # 5.2 D8 (E-7): its own work ended here
        with self._mu:  # stopped runs still owe the ends of killed children
            stopped = [r for r in self.runs.values() if r.stopped() and r.busy()]
        for run in stopped:
            with run.lock:
                self._poll(run)
                self._save(run)
        self._tick_shadows()  # 5.2 D3: no run lock is held here (each shadow takes its repo's lock)
        self._tick_abs()  # 5.2 D5: likewise (each A/B takes its repo's lock)
        self._prune_due_repos()  # 5.2 D8 (E-9): no run lock is held here

    # --- the candidate ref prune (5.2 D8, E-9) -----------------------------------------------------------------------------
    def _prune_due_repos(self) -> None:
        with self._mu:
            due = sorted(self._prune_due)
        for repo_id in due:
            try:
                done = self.prune_candidate_refs(repo_id)
            except Exception:  # noqa: BLE001 - a prune never fails the tick (it is tried again at the next run's end)
                self.counts["prune_errors"] += 1
                logger.warning("loop refs: a prune pass failed; nothing more was removed")
                done = {}
            if done is not None:
                with self._mu:
                    self._prune_due.discard(repo_id)

    def prune_candidate_refs(self, repo_id: str) -> dict | None:
        """5.2 D8 (E-9): remove a loop repo's old candidate refs (refs/heads/mc-loop/<run>/<key>: the branch that keeps a
        candidate's commit). Returns the counts; {} when it was not done and is not retried until the next run ends or
        the collector starts (the repo left Settings, the history can't be trusted, git refused); None while a run on the
        repo is live or still owes an end (tried again at the next tick). Under the repo's lock (no new run starts and no
        card is decided meanwhile); no run lock is taken.

        Never removed: a branch any worktree of the repo has checked out (the main one too; an unreadable list removes
        nothing), a ref whose commit is a waiting card's version (any run on the repo, stale or not), a run's active
        version, the mc-loop/active target, or a lineage entry that is active, approved, shadow, still a candidate or was
        ever active; nor the newest KEEP_CANDIDATE_REFS of the others (by commit date, then name). At most PRUNE_BATCH go
        a pass (the oldest first), each only while it still names the commit read (one update-ref transaction: all or
        none). Fail closed: no lineage store, or a history marked incomplete, removes nothing. Logged as counts only."""
        with self._repo_lock(repo_id):
            with self._mu:
                runs = [r for r in self.runs.values() if r.meta.get("repo_id") == repo_id]
            if any(not r.stopped() or r.busy() for r in runs):
                return None
            repo = self.l.settings().repo(repo_id)
            if repo is None:
                return {}
            path = Path(repo.path)
            protected: set[str] = set()
            for r in runs:  # (read without the run's lock, as dump() does: a stopped run makes no card and moves nothing)
                card = r.runner.pending_card()
                versions = r.runner.s["versions"]
                if card is not None and str(card["version"]) in versions:
                    protected.add(versions[str(card["version"])]["commit"])
                active = versions.get(str(r.runner.s["active"]))
                if active is not None:
                    protected.add(active["commit"])
            store = self._lineage_store(repo_id)
            with self._lineage_mu:
                if store is None or self._history_id(repo_id) in self._lineage_incomplete:
                    self.counts["prune_errors"] += 1
                    logger.warning("loop refs: a repository's history is not complete; no candidate ref was removed")
                    return {}
                protected |= lineage_protected(store)
            tip = self.loop_git(path, [*loops.GIT_GLOBAL, *NO_HOOKS, "rev-parse", "--verify", "--quiet",
                                       "--end-of-options", ACTIVE_REF])
            tip_out = (getattr(tip, "out", b"") or b"").decode("ascii", "replace").strip()
            if getattr(tip, "code", None) == 0 and L.COMMIT_RX.fullmatch(tip_out):
                protected.add(tip_out)
            elif not (getattr(tip, "code", None) == 1 and not tip_out):  # (1 and nothing: no such ref)
                self.counts["prune_errors"] += 1
                return {}
            listed = self.loop_git(path, [*loops.GIT_GLOBAL, *NO_HOOKS, "for-each-ref",
                                          "--format=%(refname) %(objectname) %(committerdate:unix)", "refs/heads/mc-loop/"])
            if getattr(listed, "code", 1) != 0 or getattr(listed, "complete", True) is not True:
                self.counts["prune_errors"] += 1
                return {}
            # D8 fix round 1: update-ref -d does not refuse a branch some worktree has checked out (the main one too)
            checked = self.loop_git(path, [*loops.GIT_GLOBAL, *NO_HOOKS, "worktree", "list", "--porcelain"])
            if getattr(checked, "code", 1) != 0 or getattr(checked, "complete", True) is not True:
                self.counts["prune_errors"] += 1
                return {}
            out = (getattr(checked, "out", b"") or b"").decode("utf-8", "replace")
            in_use = {line[len("branch "):].strip() for line in out.splitlines() if line.startswith("branch refs/heads/")}
            refs = candidate_refs(listed.out)
            free = [r for r in refs if r[1] not in in_use]
            old, kept, shielded = prune_plan(free, protected)
            shielded += len(refs) - len(free)
            removed = 0
            if old:
                request = "".join(f"delete {name} {oid}\n" for _when, name, oid in old).encode("ascii")
                done = self.loop_git(path, [*loops.GIT_GLOBAL, *NO_HOOKS, "update-ref", "--stdin"], stdin=request)
                if getattr(done, "code", 1) == 0:
                    removed = len(old)
                else:  # a ref moved meanwhile, or git refused: the whole transaction is off; tried at the next run's end
                    self.counts["prune_errors"] += 1
            counts = {"removed": removed, "kept": kept + len(old) - removed, "protected": shielded}
            self.counts["refs_pruned"] += removed
            self.counts["refs_protected"] += shielded
            if old:
                logger.info("loop refs: %d candidate refs removed, %d kept, %d protected", removed, counts["kept"],
                            counts["protected"])
            return counts

    def _tick_run(self, run: LoopRun) -> None:
        """One running run's tick (its lock held)."""
        if run.meta.get("start_ref_state") == "unchecked" and not self._check_start_ref(run, []):
            self._after(run)
            self._save(run)
            return
        self._poll(run)
        if run.stopped():
            self._after(run)
            self._save(run)
            return
        self._run_commands(run, run.runner.tick(self._now(), self._slots))
        self._after(run)
        self._save(run)

    def _count_elapsed(self, run: LoopRun) -> None:
        """5.2 D8 (E-7, the run's lock held): the monotonic time since this run's last tick in this process is time the
        loop ran (the runner sums it in its saved record). The first tick of a process only sets the mark, so the time
        the collector was down never counts; a step past ELAPSED_GAP_S (the PC slept) counts nothing.

        Only the wait between two whole ticks can be a sleep (D8 fix round 3): the launcher's own busy time (other runs'
        ticks, the stopped runs, a prune, a decision holding this run's lock) counts as run time, so a slow tick of
        another run never drops this one's time. Limit: a PC that sleeps in the middle of a tick's own work (a git call
        or a spawn) has that sleep counted."""
        now = float(self.l.mono())
        mark, done, run.mono_mark, run.mono_done = run.mono_mark, run.mono_done, now, None
        if mark is None:
            return
        # the last tick's own work (git, exports, spawns: synchronous) always counts; only the wait after it can be
        # a sleep (review 2: a slow tick is not a sleeping PC)
        work = done - mark if done is not None and mark <= done <= now else 0.0
        end, start = self._tick_end, self._tick_start
        if end is not None and start is not None and mark + work <= end <= start <= now:
            busy, idle = (end - (mark + work)) + (now - start), start - end  # the wait is only between whole ticks
        else:
            busy, idle = 0.0, now - (mark + work)
        if 0.0 <= idle <= ELAPSED_GAP_S:
            run.runner.ran(work + busy + idle)
        else:
            self.counts["elapsed_gaps"] += 1
            if work + busy > 0.0:
                run.runner.ran(work + busy)

    def _poll(self, run: LoopRun) -> None:
        wall_s = self.l.settings().wall_s
        for key, child in list(run.children.items()):
            if child["status"] != "running":
                continue
            live = run.live.get(key)
            if not self._exited(child, live):
                start = run.child_mono.get(key)
                if start is None:  # (re-adopted after a restart: the wall clock is read once, to carry its age over)
                    start = run.child_mono[key] = self.l.mono() - max(
                        0.0, self._now() - float(child.get("started_wall") or self._now()))
                # 5.2 D8 (E-7): the child's own limit runs on the monotonic clock (a wall-clock jump kills nothing)
                if self.l.mono() - start >= wall_s and not child.get("killed"):
                    child["killed"] = "limit"
                    if live is not None:
                        self.l.jobs.terminate(live.job)
                continue
            code = live.process.poll() if live is not None and live.process is not None else None  # before the kill
            if live is not None:
                self.l.jobs.terminate(live.job)  # the tree ends before anything is read
            if child["role"] == "propose":
                self._end_proposer(run, child)
            else:
                self._end_eval(run, child, code)
            self._deliver(run, child)

    def _exited(self, child: dict, live: Live | None) -> bool:
        if live is not None and live.process is not None:
            return live.process.poll() is not None
        if child.get("pid") is None or child.get("created") is None:
            return True
        return self.l.jobs.created(child["pid"]) != child["created"]

    # --- commands ---------------------------------------------------------------------------------------------------------------
    def _run_commands(self, run: LoopRun, commands: list) -> None:
        """Carry out the runner's commands; events they produce go back in (handle), and their commands are carried out
        too, in order (bounded)."""
        queue = list(commands)
        for _ in range(10_000):
            if not queue:
                return
            command = queue.pop(0)
            for event in self._command(run, command):
                queue.extend(run.runner.handle(event, self._now(), self._slots))
                run.snapshot()

    def _command(self, run: LoopRun, c) -> list:
        if isinstance(c, lr.StartChild):
            return self._start_child(run, c)
        if isinstance(c, lr.KillChild):
            return self._kill_child(run, c)
        if isinstance(c, lr.RunPreGates):
            return [self._pregates(run, c)]
        if isinstance(c, lr.EmitEvent):
            self._emit_runner_event(run, c)
        elif isinstance(c, lr.RecordCard):
            self._card_event(run, c.card["id"], c.card["version"], "pending")
        elif isinstance(c, lr.SupersedeCard):
            old = next((x for x in run.runner.s["cards"] if x["id"] == c.card_id), None)
            if old is not None:
                self._card_event(run, old["id"], old["version"], "superseded")
        elif isinstance(c, lr.CloseCard):
            card = next((x for x in run.runner.s["cards"] if x["id"] == c.card_id), None)
            if card is not None:
                self._card_event(run, card["id"], card["version"], c.outcome)
        elif isinstance(c, lr.SetActive):
            self._set_active(run, c)
        elif isinstance(c, lr.RaiseAlert):
            run.meta["alert"] = True
        return []  # Feed: the runner keeps its feed in its own record (the loop page reads it from there)

    # --- StartChild (contract 1, 7, 8) -------------------------------------------------------------------------------------
    def _start_child(self, run: LoopRun, c: lr.StartChild) -> list:
        child = run.children.get(c.key)
        if child is not None:  # contract 1: the same key again (a restart re-sent a start that was never confirmed)
            if child["status"] == "running":
                return [lr.ChildStarted(c.key, child["launch_id"])]
            if child["status"] == "ended":
                out = [lr.ChildStarted(c.key, child["launch_id"])]
                if child.get("end") is None:
                    # C9 fix round E-1: a launch that ended without an end of its own (discarded at a restart): it will
                    # never report, so it ends now as an error with its cost unknown (the runner charges the estimate
                    # and counts the look). Safer than spawning again under the same key: nothing runs twice, and the
                    # first launch's possible look and spend are counted. (_confirm_unreported_start makes this rare.)
                    out.append(lr.ProposerEnded(c.key, False, None, None) if child["role"] == "propose"
                               else lr.EvalEnded(c.key, "error", None, None))
                    return out
                child["delivered"] = False
                out.append(self._end_event(run, child))
                child["delivered"] = True
                return out
            run.children.pop(c.key, None)  # a start that never ran: started again under the same key
        with self.l._lock:  # fix round M-a: the check and the "starting" child under one lock (a restart counts it)
            restarting = self.l._restart_under_way()
            free = not restarting and self.l.active_count() < self.l.settings().max_runs
            if free:
                child = self._new_child(run, c)
        if not free:
            self.counts["refused_restart" if restarting else "refused"] += 1
            return [lr.ChildRefused(c.key)]  # contract 7: never remembered
        try:
            self._save(run)  # contract 8: write-ahead, before anything is spawned
        except Exception:  # noqa: BLE001 - 5.2 FX1 (D9 chaos D): e.g. a full disk
            # Nothing was spawned, so the child never existed: it goes (freeing its launch slot, which active_count
            # counted) and the runner hears a refusal, so it asks again on its next tick. Contract 8 holds: no child
            # runs without a saved record. The tick's own later save still raises, so the error is logged as before.
            with self.l._lock:
                run.children.pop(c.key, None)
                run.child_mono.pop(c.key, None)
            self.counts["refused_unsaved"] += 1
            return [lr.ChildRefused(c.key, unsaved=True)]  # (fix round E4: its own words in the feed)
        return self._spawn_child(run, c, child)

    def _new_child(self, run: LoopRun, c: lr.StartChild) -> dict:
        launch_id = str(uuid.uuid4())
        run.meta["seq"] = run.meta.get("seq", 0) + 1
        run.child_mono[c.key] = float(self.l.mono())
        child = {"key": c.key, "role": c.role, "launch_id": launch_id, "status": "starting", "pid": None,
                 "created": None, "started_wall": self._now(), "worktree": None, "branch": None, "split": c.split,
                 "version": c.version, "commit": c.commit, "repeat": c.repeat, "iteration": c.iteration,
                 "killed": False, "end": None, "delivered": False, "ended_wall": None, "out": None,
                 "session_id": str(uuid.uuid4()) if c.role == "propose" else None, IN_TASK_JOB: None,
                 CEILING_KEY: c.ceiling if c.role == "eval" else None}
        if c.role == "propose":
            child["worktree"] = str(self.l.worktrees / L.repo_dir_name(run.meta["repo_id"])
                                    / f"loop-{short(run.run_id)}-{run.meta['seq']}")
            child["branch"] = f"mc-loop/{short(run.run_id)}/{marker_key(c.key)}"
        run.children[c.key] = child
        return child

    def _spawn_child(self, run: LoopRun, c: lr.StartChild, child: dict) -> list:
        try:
            if c.role == "propose":
                immediate = self._spawn_proposer(run, child, c)
            else:
                immediate = self._spawn_eval(run, child, c)
        except Exception:  # noqa: BLE001 - a start that fails is a child that ended with an error (never a stuck step)
            self._cleanup_child(run, child)
            immediate = self._failed_end(child, "error")
        if immediate is not None:  # it ended before it ran (an export the eval refused, a failed spawn)
            child["status"], child["end"], child["ended_wall"] = "ended", immediate, self._now()
            self._save(run)
            return [self._deliver_now(run, child)]
        self.counts["spawned"] += 1
        self._save(run)
        return [lr.ChildStarted(c.key, child["launch_id"])]

    def _failed_end(self, child: dict, outcome: str, message: str = "") -> dict:
        if child["role"] == "propose":
            return {"ok": False, "commit": None, "cost": 0.0}
        return {"outcome": outcome, "cost": 0.0, "message": message[:300]}

    def _marker(self, run: LoopRun, child: dict) -> str | None:
        return make_marker(run.run_id, child["iteration"], child["key"])

    def _dir(self, run: LoopRun) -> Path:
        return self.l.folder / LOOPS_DIR / run.run_id

    def _ensure_dirs(self, run: LoopRun) -> Path:
        self.l.ensure_folder()
        top = self.l.folder / LOOPS_DIR
        top.mkdir(exist_ok=True)  # inherits the private launch folder's ACL
        folder = top / run.run_id
        for name in ("", "work", "exports", "out", "notes", "temp", "temp/temp", "temp/local", "temp/roaming"):
            (folder / name).mkdir(exist_ok=True)
        return folder

    def _spawn_proposer(self, run: LoopRun, child: dict, c: lr.StartChild) -> dict | None:
        template = self._template()
        cli = self.l.cli()
        if template.version != run.meta.get("template_version"):  # review M3: only the template the user signed for
            self.counts["template_changed"] += 1
            return self._failed_end(child, "error")  # nothing runs; the runner's crash rule stops the loop
        if cli is None:
            return self._failed_end(child, "error")
        repo, wt = Path(run.meta["repo_path"]), Path(child["worktree"])
        self.l._ensure_worktrees(wt.parent)
        git = self.l.git
        branch_ref = f"refs/heads/{child['branch']}"
        had_branch, had_folder = self._ref_exists(repo, branch_ref), os.path.lexists(wt)
        if git(repo, [*NO_HOOKS, *NO_LINKS, "worktree", "add", "--no-checkout", "-b", child["branch"], str(wt),
                      c.commit]).code != 0:
            # 5.2 D8: git makes the branch before the worktree, so a failed add can leave the branch behind (and a half-made
            # folder). Only what this add made goes: a branch that was not there before, and only while it still names
            # the commit it was made at; a folder that was not there before, never through a link.
            if not had_branch:
                git(repo, [*NO_HOOKS, "update-ref", "-d", branch_ref, c.commit])
            if not had_folder:
                # D8 fix round 2: only this add's own entry, if it got that far (its result is ignored: "not a working
                # tree" when it did not); never a repo-wide `worktree prune`, which drops other worktrees' missing entries
                git(repo, [*NO_HOOKS, "worktree", "remove", "--force", "--", str(wt)])
                if os.path.lexists(wt) and _plain_dir(wt) and not holds_link(wt):
                    loops.remove_tree(wt)
            return self._failed_end(child, "error")
        # C9 fix round E-2: from here on, every failed end removes the worktree and its branch (_cleanup_child)
        if git(wt, [*NO_HOOKS, *NO_LINKS, "sparse-checkout", "set", "--no-cone", *loops.SPARSE_PATTERNS]).code != 0 \
                or git(wt, [*NO_HOOKS, *NO_LINKS, "checkout", child["branch"]]).code != 0:
            self._cleanup_child(run, child)
            return self._failed_end(child, "error")
        if os.path.lexists(wt / "immutable") or os.path.lexists(wt / "data" / "private") or holds_link(wt):
            self._cleanup_child(run, child)  # the sparse checkout must leave them out (plan 5.3); S-2: no link at all
            return self._failed_end(child, "error")
        self.l._write_worktree_settings(wt, L.worktree_settings_text(L.hooks_command(self.l.mc_dir)))
        notes = "none"
        parent = c.parent or {}
        source = run.meta.get("notes", {}).get(str(parent.get("number")))
        if source and copy_regular(self._dir(run) / "notes" / source, wt / NOTES_DIR, "failures.json", MAX_NOTES_BYTES):
            notes = f"{NOTES_DIR}/failures.json"  # S-2: as tried.json is written (no link followed or replaced)
        tried = self._write_tried(run, wt, parent)
        driver = b""
        try:
            with open(wt / "driver.md", "rb") as handle:
                driver = handle.read(MAX_DRIVER_BYTES + 1)
        except OSError:
            pass
        driver_text = driver[:MAX_DRIVER_BYTES].decode("utf-8", "replace")

        def number(value) -> str:
            return f"{value:.3f}" if _num_ok(value, -1e9, 1e9) else "unknown"
        values = {"loop_iteration": str(int(c.iteration)), "loop_parent": str(int(parent.get("number") or 0)),
                  "loop_practice": number(parent.get("practice")), "loop_check": number(parent.get("check")),
                  "loop_notes": notes, "loop_tried": tried}
        prompt = L.render(template.prompt, values) + "\n\n# driver.md\n\n" + driver_text
        model = run.meta["models"]["proposer"]
        denies = [*template.disallowed_tools, *runtime_denies(repo, self.l.folder.parent)]
        argv = L.build_argv(str(cli[0]), session_id=child["session_id"], resume=None, mode=template.permission_mode,
                            model=model, max_turns=template.max_turns,
                            allowed=(*template.allowed_tools, *worktree_read_rules(wt)),
                            disallowed=tuple(dict.fromkeys(denies)), pipeline=True)
        check_proposer_argv(argv, wt)
        env = clean_env(self.l.env)
        marker = self._marker(run, child)
        if marker is not None:
            env[MARKER_ENV] = marker
        env.update(self.child_env_extra)
        folder = self._ensure_dirs(run)
        out_path = folder / f"{child['launch_id']}.out"
        jobs = self.l.jobs
        if self.l._breakaway is None:
            self.l._breakaway = jobs.breakaway()
        job = jobs.create(job_name(child["launch_id"]))  # named: the proposer outlives a collector restart (re-adopted)
        try:
            with open(out_path, "xb") as out:
                spawned = jobs.spawn(argv, cwd=str(wt), env=env, stdout=out, job=job, flags=self.l._breakaway.flag)
        except BaseException:
            jobs.terminate(job)
            jobs.close(job)
            raise
        run.live[child["key"]] = Live(job, spawned.process)
        child.update(pid=spawned.pid, created=spawned.created, status="running", out=str(out_path),
                     in_task_job=self.l._breakaway.state == "not allowed")  # C2b fix round H1: it shares our job
        self._save(run)
        stdin = getattr(spawned.process, "stdin", None)
        if stdin is not None:
            try:
                stdin.write(prompt.encode("utf-8"))  # the prompt only on stdin, never in argv, a file or a log
                stdin.close()
            except OSError:
                pass
        return None

    def _active_tip(self, repo: Path) -> str:
        """mc-loop/active's commit, ZERO_OID when it is not there (or not readable: as the launch has always read it)."""
        tip = self.l.git(repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", ACTIVE_REF])
        out = (getattr(tip, "out", b"") or b"").decode("ascii", "replace").strip()
        return out if getattr(tip, "code", None) == 0 and L.COMMIT_RX.fullmatch(out) else ZERO_OID

    def _ref_exists(self, repo: Path, ref: str) -> bool:
        """Whether `ref` names a commit in `repo` (an unreadable answer counts as there: nothing is deleted on a guess)."""
        got = self.l.git(repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"])
        return not (getattr(got, "code", None) == 1 and not (getattr(got, "out", b"") or b"").strip())

    def _write_tried(self, run: LoopRun, wt: Path, parent: Mapping) -> str:
        """S5 item 1: NOTES_DIR/tried.json in the proposer's worktree, or "none". Written first as a regular file under
        the run's notes folder, size checked, then copied in (as the failure notes: nothing is read from the worktree)."""
        number = parent.get("number")
        if not _num_ok(number, 0, lr.MAX_VERSION, int):
            return "none"
        repo = Path(run.meta["repo_path"])
        data = tried_doc(run.runner.s["versions"], number,
                         lambda base, commit: harness_diff(self.loop_git, repo, base, commit, MAX_TRIED_DIFF_LINES,
                                                           MAX_TRIED_DIFF_BYTES))
        if data is None:
            return "none"
        src = self._ensure_dirs(run) / "notes" / f"tried-v{int(number)}.json"
        if len(data) > MAX_TRIED_BYTES or not write_regular(src, data):
            return "none"
        if not src.is_file() or src.is_symlink() or src.stat().st_size > MAX_TRIED_BYTES:
            return "none"
        folder = wt / NOTES_DIR
        if os.path.lexists(folder) and not _plain_dir(folder):
            return "none"  # a link, a junction or a file where the notes folder goes: nothing is written through it
        folder.mkdir(exist_ok=True)
        if not write_regular(folder / TRIED_FILE, data):
            return "none"
        return f"{NOTES_DIR}/{TRIED_FILE}"

    def _template(self) -> "L.Template":
        settings = self.l.settings()
        source = L.template_source(self.l.git, self.l.dashboard, settings.template_ref, None)
        return L.load_template(self.l.git, self.l.dashboard, PROPOSER_TEMPLATE, source[1])

    def _spawn_eval(self, run: LoopRun, child: dict, c: lr.StartChild) -> dict | None:
        folder = self._ensure_dirs(run)
        for sub in ("exports", "work", "out"):  # one eval at a time per loop: what the last one left goes, unread
            loops.remove_tree(folder / sub)
            (folder / sub).mkdir()
        # fix round L-c: this launch's own export and output folders (a late cleanup of another child never reaches them)
        exports, work, out_dir = folder / "exports" / child["launch_id"], folder / "work", folder / "out" / child["launch_id"]
        exports.mkdir()
        out_dir.mkdir()
        # C9: `work` gets no .claude/settings.json. b53f5ec wrote the A5 observe entries there for the grader's
        # `claude -p --setting-sources project` calls, but a live check (2026-11-24: the file was there, 4858 bytes,
        # and the calls' rows stayed unfiled) showed the CLI runs no project hooks in those calls. They are filed by
        # process ancestry instead (loop_of_process: the registry asks for each claude process it sees).
        repo, git = Path(run.meta["repo_path"]), self.loop_git
        cli = self.l.cli()
        if cli is None or self.python is None:
            return self._failed_end(child, "error")
        try:  # the grader that runs: a fresh export at the pin, its hash checked
            grader = loops.export_grader(git, repo, run.meta["pin"], exports, expect_hash=run.meta["pin_hash"])
        except loops.ExportError as exc:
            return self._failed_end(child, "grader_refused", str(exc))
        try:  # the candidate's own grader files must still be the pin's (tamper, again, at eval time)
            if c.commit != run.meta["pin"] and loops.grader_hash_at(git, repo, c.commit, exports) != run.meta["pin_hash"]:
                return self._failed_end(child, "grader_refused", "Grader files changed.")
        except loops.ExportError as exc:
            return self._failed_end(child, "grader_refused", str(exc))
        try:
            harness = loops.export_harness(git, repo, c.commit, exports)
        except loops.ExportError as exc:
            return self._failed_end(child, "harness_refused", str(exc))
        data = exports / "data"
        try:
            saved_jobs.export_tree(self.l.git, repo, run.meta["pin"], ("data/train", "data/dev"), data)
        except Exception:  # noqa: BLE001 - the loop's own data could not be exported: an error (a crash), not a turn-down
            return self._failed_end(child, "error")
        out_path = out_dir / f"{child['launch_id']}.json"
        argv = [self.python, "-I", str(grader.root / "immutable" / "eval.py"), "--harness", str(harness.harness),
                "--split", c.split, "--out", str(out_path), "--repeat", str(int(c.repeat)),
                "--data", str(data / "data"), "--cli", str(cli[0])]
        if child.get(CEILING_KEY):  # 5.2 D4: one of the loop's free checks (the runner names only the loop's own)
            if child[CEILING_KEY] not in run.runner.spec.ceiling_checks:
                return self._failed_end(child, "error")
            argv += [loops.CEILING_ARG, child[CEILING_KEY]]
        elif c.split == "holdout":  # 5.2 DF-A fix round (M1): the record learns of this look before it is taken
            self._lineage_looks(run, run.runner.unseen_looks() + int(c.repeat))
        env = model_env(os.environ if self.l.env is None else self.l.env, folder / "temp", self._marker(run, child))
        env.update(self.child_env_extra)
        jobs = self.l.jobs
        if self.l._breakaway is None:
            self.l._breakaway = jobs.breakaway()
        job = jobs.create(job_name(child["launch_id"]), named=False)  # never reopened, so anonymous
        try:
            jobs.kill_on_close(job)  # a collector crash ends the tree too (an eval can't be adopted)
            with open(folder / f"{child['launch_id']}.out", "xb") as out:
                spawned = jobs.spawn(argv, cwd=str(work), env=env, stdout=out, job=job, flags=self.l._breakaway.flag)
        except BaseException:
            jobs.terminate(job)
            jobs.close(job)
            raise
        stdin = getattr(spawned.process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except OSError:
                pass
        run.live[child["key"]] = Live(job, spawned.process)
        child.update(pid=spawned.pid, created=spawned.created, status="running", out=str(out_path))
        self._save(run)
        return None

    # --- ends ----------------------------------------------------------------------------------------------------------------
    def _end_proposer(self, run: LoopRun, child: dict, lost: bool = False) -> None:
        """The proposer ended: its cost from the CLI result, its snapshot (the worktree committed on its branch, minus
        .claude/ and the notes), then the worktree goes (the branch keeps the candidate's commit reachable)."""
        result = None
        try:
            with open(self._dir(run) / f"{child['launch_id']}.out", "rb") as handle:
                raw = handle.read(L.MAX_STDOUT_BYTES + 1)
            if len(raw) <= L.MAX_STDOUT_BYTES:
                result = L.parse_result(raw, self.l.hash_value)
        except OSError:
            pass
        # fix round M-b: no CLI result (or none with a cost): unknown, so the runner charges the step's estimate
        cost = result.total_cost_usd if result is not None and result.total_cost_usd is not None else None
        ok = result is not None and result.is_error is False and result.subtype in (None, "success") \
            and not child.get("killed")
        claimed = claimed_of(raw) if result is not None else loop_gates.NOT_GIVEN  # 5.2 D2: a fixed word, never the text
        commit = None
        if ok and child.get("worktree") and os.path.isdir(child["worktree"]):
            commit = snapshot_worktree(self.l.git, child["worktree"], child["branch"], child["key"])
        self._cleanup_child(run, child, keep_branch=commit is not None)
        child.update(status="ended", ended_wall=self._now(),
                     end={"ok": bool(ok),  # lost or not: a finished CLI result in its stdout counts (review L4)
                                  "commit": commit, "cost": None if cost is None else float(min(cost, 1000.0)),
                                  "claimed": claimed})
        self.counts["ended"] += 1

    def _end_eval(self, run: LoopRun, child: dict, code: int | None) -> None:
        """The eval ended with exit `code` (None: unknown, as after a restart: an error). Exit 0 and a valid file: ok."""
        out = Path(child["out"]) if child.get("out") else None
        end = {"outcome": "error", "cost": None, "message": ""}
        if code == 0 and out is not None and not child.get("killed"):
            end = {"outcome": "no_file", "cost": None, "message": ""}
            if out.is_file() and out.stat().st_size <= MAX_EVAL_OUT:
                end = {"outcome": "ok", "cost": 0.0, "message": ""}
        if end["outcome"] == "ok":
            try:
                parsed = self._read_eval(run, child)
                end["cost"] = parsed.cost_usd
            except loops.LoopError:
                end = {"outcome": "no_file", "cost": None, "message": ""}
        if end["outcome"] != "ok":  # fix round M-b: the partial cost the eval wrote, else unknown (None)
            end["cost"] = partial_cost(out)
        if child.get("killed") == "limit":  # 5.2 FX1 (D9 chaos F4): ended at the time limit, so worded as that
            end["outcome"] = "limit"
        child.update(status="ended", ended_wall=self._now(), end=end)
        self.counts["ended"] += 1

    def _read_eval(self, run: LoopRun, child: dict) -> loops.EvalFile:
        spec = run.runner.spec
        with open(child["out"], "rb") as handle:
            raw = handle.read(MAX_EVAL_OUT + 1)
        if len(raw) > MAX_EVAL_OUT:
            raise loops.LoopError("The eval file is too large.")
        return loops.read_eval_file(raw, split=child["split"], primary=spec.primary, runs=int(child["repeat"]),
                                    items=spec.splits[child["split"]], declared=spec.slices)  # 5.2 D5

    def _end_event(self, run: LoopRun, child: dict):
        end = child["end"]
        if child["role"] == "propose":
            claimed = end.get("claimed")  # 5.2 D2: one fixed word; else None (the runner reads it as not given)
            return lr.ProposerEnded(child["key"], bool(end["ok"]), end.get("commit"), _cost_of(end),
                                    claimed if bool(end["ok"]) and claimed in loop_gates.TRY_KINDS else None)
        if end["outcome"] == "ok":
            try:
                file = self._read_eval(run, child)
            except (OSError, loops.LoopError):
                return lr.EvalEnded(child["key"], "no_file", None, 0.0)
            return lr.EvalEnded(child["key"], "ok", file)
        return lr.EvalEnded(child["key"], end["outcome"], None, _cost_of(end), end.get("message") or "")

    def _deliver(self, run: LoopRun, child: dict, replay: bool = False) -> None:
        """Hand a child's end to the runner (once), then the eval's side effects (its score events, the practice notes) and
        the leftovers go."""
        if child.get("end") is None or child.get("delivered"):
            return
        self._save(run)  # the end is recorded before it is handed over (a crash in between replays it)
        event = self._deliver_now(run, child)
        if replay:
            self.counts["replayed"] += 1
        commands = run.runner.handle(event, self._now(), self._slots)
        self._store_unseen(run, child, event)  # 5.2 BR: (after the runner took the scores, so only scores it kept)
        run.snapshot()
        if run.restarted:
            self._run_commands(run, commands)

    def _deliver_now(self, run: LoopRun, child: dict):
        event = self._end_event(run, child)
        child["delivered"] = True
        if isinstance(event, lr.EvalEnded) and event.eval_file is not None:
            self._eval_side_effects(run, child, event.eval_file)
        if child["role"] == "eval":
            self._cleanup_child(run, child)
        return event

    def _eval_side_effects(self, run: LoopRun, child: dict, file: loops.EvalFile) -> None:
        spec = run.runner.spec
        # S-1: a stopped run's notes are gone for good (a late end of a killed eval never brings them back)
        if child["split"] == "train" and file.artifact and child.get("version") is not None and not run.stopped():
            src = Path(child["out"]).with_name(Path(child["out"]).stem + ".failures.json")
            name = f"v{int(child['version'])}.json"
            if copy_regular(src, self._dir(run) / "notes", name, MAX_NOTES_BYTES):  # S-2: no link read or written
                run.meta.setdefault("notes", {})[str(int(child["version"]))] = name
        if getattr(file, "dataset", None) is not None:  # 5.2 D6: its look (counted at its start) is the new version's
            own = int(child.get("repeat") or 1) if child["split"] == "holdout" and not child.get(CEILING_KEY) else 0
            version = child.get("version")
            self._dataset_seen(run.meta["repo_id"], run.meta["pin_hash"], file.dataset, own,
                               int(version) if isinstance(version, int) else None)
        self._score_events(run, child, file, spec)

    def _score_events(self, run: LoopRun, child: dict, file: loops.EvalFile, spec: loops.LoopSpec) -> None:
        first = file.runs[0] if file.runs else None
        if first is None or child.get(CEILING_KEY):  # 5.2 D4: a free check is no version's score (the lineage has it)
            return
        metrics = {k: float(v) for k, v in list(first.metrics.items())[:schema.MAX_METRICS]
                   if schema.METRIC_NAME_RX.fullmatch(k) and abs(v) <= schema.MAX_METRIC_VALUE}
        if spec.primary not in metrics:
            return
        base = {"source": "dashboard", "dataset_id": spec.name, "split": child["split"], "primary": spec.primary,
                "direction": "higher" if spec.direction == "max" else "lower", "launch_id": child["launch_id"],
                "parsed_from": "run_output"}
        ts = L.now_ts(self.l.wall())
        native = f"loop:{run.run_id}:score:{child['key']}"
        events = [lambda: self._loop_event("eval.score", run, native, {**base, "metrics": metrics}, ts)]
        for i, (item, result) in enumerate(sorted(first.items.items())[:MAX_ITEM_EVENTS]):
            data = {**base, "metrics": {"score": float(result.score), "pass": 1 if result.passed else 0},
                    "primary": "score", "item_key": self.l.hash_value(f"loop-item:{spec.name}:{item}")}
            events.append(lambda d=data, i=i: self._loop_event("eval.score", run, f"{native}:item:{i}", d, ts))
        self.l._emit_built(lambda: [build() for build in events])

    def _cleanup_child(self, run: LoopRun, child: dict, keep_branch: bool = False) -> None:
        """A child's job handle, worktree, exports and output files go (deleted unread). A proposer's branch is kept when it
        holds the candidate's commit."""
        run.child_mono.pop(child["key"], None)
        live = run.live.pop(child["key"], None)
        if live is not None:
            try:
                self.l.jobs.terminate(live.job)
                self.l.jobs.close(live.job)
            except Exception:  # noqa: BLE001
                pass
        folder = self._dir(run)
        for path in (folder / f"{child['launch_id']}.out",):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if child["role"] == "eval":  # fix round L-c: only this launch's folders
            for sub in ("exports", "out"):
                loops.remove_tree(folder / sub / child["launch_id"])
        if child["role"] == "propose" and child.get("worktree"):
            repo = Path(run.meta["repo_path"])
            self.l.git(repo, [*NO_HOOKS, "worktree", "remove", "--force", child["worktree"]])
            if os.path.isdir(child["worktree"]):
                loops.remove_tree(Path(child["worktree"]))
                self.l.git(repo, ["worktree", "prune"])
            if not keep_branch and child.get("branch"):
                self.l.git(repo, [*NO_HOOKS, "branch", "-D", "--end-of-options", child["branch"]])

    def _discard_child(self, run: LoopRun, child: dict, ran: bool = False) -> None:
        """A child that is gone after a restart without an end of its own. One that never ran (still "starting" and not
        `ran`) is forgotten (its key is asked for again); one that ran (an eval) stays as ended with no end of its own,
        so the runner counts it lost (C9 E-1: _confirm_unreported_start)."""
        self._cleanup_child(run, child)
        run.children.pop(child["key"], None) if child["status"] == "starting" and not ran else child.update(
            status="ended", ended_wall=self._now(), end=None, delivered=True)

    def _may_have_run(self, run: LoopRun, child: dict) -> bool:
        """5.2 D8: whether a child saved as "starting" may have been spawned: its stdout file (made, exclusively, just
        before the spawn) exists. A crash between that file and the spawn reads as "may have run": the safe side (its
        estimate is charged; nothing runs twice under one key)."""
        return os.path.lexists(self._dir(run) / f"{child['launch_id']}.out")

    # --- KillChild (contract 2) ----------------------------------------------------------------------------------------------
    def _kill_child(self, run: LoopRun, c: lr.KillChild) -> list:
        child = run.children.get(c.key)
        if child is None or (c.launch_id is not None and child["launch_id"] != c.launch_id):
            # never started here, or an older launch under that key: its end now, cost unknown (0)
            role = _role_of(c.key)
            if role == "propose":
                return [lr.ProposerEnded(c.key, False, None, 0.0)]
            return [lr.EvalEnded(c.key, "error", None, 0.0)]
        if child["status"] == "running":
            child["killed"] = child.get("killed") or "kill"
            live = run.live.get(c.key)
            if live is not None:
                self.l.jobs.terminate(live.job)
            return []  # its end comes on the next tick (contract 2)
        if child["status"] == "starting":
            run.children.pop(c.key, None)
            self._cleanup_child(run, child)
        elif child.get("delivered") and child.get("end") is not None:
            return []  # its end was already handed over
        role = child["role"]
        if child.get("end") is not None and not child.get("delivered"):
            return [self._deliver_now(run, child)]
        child.update(status="ended", delivered=True)
        return [lr.ProposerEnded(c.key, False, None, 0.0) if role == "propose" else lr.EvalEnded(c.key, "error", None, 0.0)]

    # --- RunPreGates (contract 3) --------------------------------------------------------------------------------------------
    def _pregates(self, run: LoopRun, c: lr.RunPreGates) -> lr.PreGateFacts:
        repo, git = Path(run.meta["repo_path"]), self.loop_git
        folder = self._ensure_dirs(run) / "exports" / "pregates"  # fix round L-c: its own folder
        loops.remove_tree(folder)
        folder.mkdir()
        changed, modes, numstat, names = (), (), (), ()
        harness_error = grader_error = None
        grader_hash = tree_hash = None
        line_counts: dict = {}
        try:
            names = tuple(loops.diff_name_status(git, repo, c.parent_commit, c.commit))
            changed = tuple(p for _s, p in names)
            modes = tuple(loops.diff_new_modes(git, repo, c.parent_commit, c.commit))
            numstat = tuple(loops.diff_numstat(git, repo, c.parent_commit, c.commit))
        except loops.ExportError as exc:
            harness_error = str(exc)
        try:
            grader_hash = loops.grader_hash_at(git, repo, c.commit, folder)
        except loops.ExportError as exc:
            grader_error = str(exc)
        try:
            with loops.export_harness(git, repo, c.commit, folder) as exported:
                tree_hash = exported.tree_hash
                line_counts = loops.harness_line_counts(exported.harness)
        except loops.ExportError as exc:
            harness_error = harness_error or str(exc)
        loops.remove_tree(folder)
        shape = None  # 5.2 D2: the edit's counts for the derived try kind (none when the diff could not be read)
        if harness_error is None:
            shape = edit_shape_of(git, repo, c.parent_commit, c.commit, names, numstat)
        harness_stats = [(a, d) for a, d, p in numstat if p.startswith(loops.HARNESS)]
        run.meta.setdefault("diffs", {})[c.commit] = {
            "files": len(harness_stats), "added": sum(a or 0 for a, _d in harness_stats),
            "removed": sum(d or 0 for _a, d in harness_stats)} if harness_error is None else None
        error = ("harness", harness_error) if harness_error is not None else \
            ("grader", grader_error) if grader_error is not None else None
        return lr.PreGateFacts(c.key, changed_paths=changed, new_modes=modes, grader_hash=grader_hash,
                               tree_hash=tree_hash if error is None else tree_hash, line_counts=line_counts,
                               name_status=names, numstat=numstat, export_error=error, shape=shape)

    # --- SetActive (item 5; 5.2 D3: an approval is no longer going live) -------------------------------------------------
    def _set_active(self, run: LoopRun, c: lr.SetActive) -> None:
        """The runner approved a version: the run builds on it (its own record). 5.2 D3: that is all. It is `approved`
        in the lineage, and neither the record's active version nor the mc-loop/active ref moves: only a go-live or a
        revert (promote_commit, each with its own Hello) does, and the ref mirrors the record then."""
        repo_id = run.meta["repo_id"]
        with self._mu:
            known = self.versions.setdefault(repo_id, [])
            if not any(v["commit"] == c.commit for v in known):
                known.append({"number": c.version, "commit": c.commit, "tree_hash": c.tree_hash})
                del known[:-1000]
        self._save(run)

    # --- events ----------------------------------------------------------------------------------------------------------------
    def _project_label(self, run: LoopRun) -> str | None:
        """C9 (planner): the loop repo's project, as for every other script run (launcher._repo_project): the salted hash
        of its folder's project key, so the loop's row shows under the loop repo's name, not "No project". None when the
        path names no project. The path itself is never stored."""
        return projects.project_hash_of(run.meta["repo_path"], self.l.hash_value)

    def _loop_event(self, etype: str, run: LoopRun, native: str, data: dict, ts: str | None = None) -> dict:
        return self.l._event(etype, run.run_id, native, data, ts or L.now_ts(self.l.wall()),
                             kind=schema.AGENT_KIND_SCRIPT)

    def _emit_runner_event(self, run: LoopRun, c: lr.EmitEvent) -> None:
        f = dict(c.fields)
        f.pop("run_id", None)
        version = f.get("version")
        native = {"loop.started": f"loop:{run.run_id}:started", "loop.stopped": f"loop:{run.run_id}:stopped",
                  "harness.proposed": f"loop:{run.run_id}:harness.proposed:{version}",
                  "harness.accepted": f"loop:{run.run_id}:harness.accepted:{version}",
                  "harness.rejected": f"loop:{run.run_id}:harness.rejected:{version}:{f.get('by')}"}.get(c.type)
        if native is None:
            self.counts["event_errors"] += 1
            return
        keep = {"loop.started": ("version", "iterations", "best_of", "cost_cap_usd"), "loop.stopped": ("reason",),
                "harness.proposed": ("version", "commit", "tree_hash", "parent", "iteration"),
                "harness.accepted": ("by", "version"),
                "harness.rejected": ("by", "gate", "reason", "version")}[c.type]
        data = {k: f[k] for k in keep if f.get(k) is not None}
        before = self.l.counts["event_errors"]
        self.l._emit_built(lambda: [self._loop_event(c.type, run, native, data)])
        self.counts["event_errors"] += self.l.counts["event_errors"] - before

    def _card_event(self, run: LoopRun, card_id: str, version: int, status: str) -> None:
        number = int(card_id.rsplit(":card", 1)[1])
        self.l._emit_built(lambda: [self._loop_event("loop.card", run, f"loop:{run.run_id}:card:{number}:{status}",
                                                     {"card": number, "version": version, "status": status})])

    @staticmethod
    def _run_outcome(run: LoopRun) -> str:
        """A stopped run's run.ended outcome: fail for the crash stop (the alert), cancelled for the user's, else
        success (one rule: the end and its resend at a start, FX1)."""
        reason = run.runner.s["stop_reason"]
        outcome = "fail" if run.meta.get("alert") or reason == "crashes" else "cancelled" if reason == "user" \
            else "success"
        return outcome

    def _after(self, run: LoopRun) -> None:
        """A stopped run's run.ended (once): fail for the crash stop (the alert), cancelled for the user's, else success;
        and its looks are added to the repo's record for later runs at the same pin."""
        if not run.stopped() or run.meta.get("run_ended"):
            return
        key = f"{run.meta['repo_id']}:{run.meta['pin_hash']}"
        looks = run.runner.s["looks"].get(run.meta["pin_hash"], {})
        prior = run.runner.s["run"].get("prior_looks") or {}
        with self._mu:  # 5.2 D6 review 4: ended and folded at once (_holdout_looks never sees neither)
            run.meta["run_ended"] = True
            total = self.looks.setdefault(key, {s: 0 for s in loops.SPLITS})
            for split in loops.SPLITS:  # 5.2 DF-A fix round (M1): onto the count the run started from (floored by
                # the record then), never onto a lower state total, so a lost count is not carried forward
                base = max(int(total[split]), int(prior.get(split, 0)))
                total[split] = min(lr.MAX_LOOKS, base + int(looks.get(split, 0)))
        with self._mu:  # 5.2 D8 (E-9): its repo's candidate refs are pruned once nothing on it is live (tick)
            self._prune_due.add(run.meta["repo_id"])
        outcome = self._run_outcome(run)
        took = int(max(0.0, self._now() - float(run.meta.get("created_wall", self._now()))) * 1000)
        self.l._emit_built(lambda: [self._loop_event("run.ended", run, f"loop:{run.run_id}:run.ended",
                                                     {"outcome": outcome, "duration_ms": took,
                                                      "exit_reason": "finished"})])
        # S-1: the notes too (practice failures with questions, answers and model output; tried-v*.json with diffs)
        for name in ("exports", "out", "temp", "work", "notes"):
            remove_folder_in(self._dir(run), name)
        self._remove_start_ref(run)

    # --- the marker (item 11) --------------------------------------------------------------------------------------------------
    def marker_parent(self, marker, session: str | None = None) -> str | None:
        """The loop run a valid marker names, when that exact (run, iteration, key) is one of its children that is running
        or ended within MARKER_TTL_S, and, for a proposer, `session` is the session id the wiring gave it (fix round L-d:
        an eval's model calls choose their own); else None (an unknown or forged marker files nothing). Never raises."""
        marker = valid_marker(marker)
        if marker is None:
            self.counts["markers_ignored"] += 1
            return None
        run_id, iteration, key = marker.split(":")
        with self._mu:
            run = self.runs.get(run_id)
        if run is None:
            self.counts["markers_ignored"] += 1
            return None
        now = self._now()
        for child in list(run.children.values()):
            if marker_key(child["key"]) == key and str(child["iteration"]) == iteration and (
                    child["status"] in LIVE_STATUSES
                    or (child.get("ended_wall") is not None and now - child["ended_wall"] <= MARKER_TTL_S)) \
                    and (child["role"] != "propose" or (isinstance(session, str) and session == child["session_id"])):
                self.counts["markers_filed"] += 1
                return run.run_id
        self.counts["markers_ignored"] += 1
        return None

    def loop_of_process(self, pid, created) -> str | None:
        """C9: the loop run whose running eval started the process `pid` created at `created` (a FILETIME), directly or
        up to MAX_ANCESTRY levels below it (the grader's own `claude -p` calls, a pipeline slot's too); else None. Each
        step up takes the parent pid Windows recorded and that pid's process NOW, and stops when that process was
        created after the one below it (the parent ended and its pid was reused) or is gone. Only a running eval child
        whose pid AND creation time match counts. The registry asks this for each claude process it sees, so the eval's
        calls are filed under the loop without hooks (the CLI runs none in them). Never raises."""
        if type(pid) is not int or type(created) is not int:
            return None
        try:
            with self._mu:
                runs = list(self.runs.values())
            anchors = {}
            for run in runs:  # (children are added under run.lock, not _mu: a copy, and any error is a None)
                for c in list(run.children.values()):
                    if c["role"] == "eval" and c["status"] in LIVE_STATUSES and type(c.get("pid")) is int                             and type(c.get("created")) is int:
                        anchors[(c["pid"], c["created"])] = run.run_id
            if not anchors:
                return None
            jobs = self.l.jobs
            if jobs.created(pid) != created:  # review L3: the process asked about is still the one created then
                return None
            for _depth in range(MAX_ANCESTRY):
                parent = jobs.parent_of(pid)
                born = jobs.created(parent) if type(parent) is int else None
                if type(born) is not int or born > created:
                    return None
                found = anchors.get((parent, born))
                if found is not None:
                    self.counts["processes_filed"] += 1
                    return found
                pid, created = parent, born
        except Exception:  # noqa: BLE001 - the registry never fails on the wiring's account
            return None
        return None

    # --- reads (the routes) ---------------------------------------------------------------------------------------------------
    def _get(self, run_id) -> LoopRun:
        if not isinstance(run_id, str) or not lr.RUN_ID_RX.fullmatch(run_id):
            raise WiringError(400, "invalid request", "That is not a loop run id.")
        with self._mu:
            run = self.runs.get(run_id)
        if run is None:
            raise WiringError(404, "unknown loop", "No such loop run.")
        return run

    def list_rows(self, privacy: str = "full") -> dict:
        privacy = privacy if privacy in L.PRIVACY_LEVELS else "full"  # S-3: an unknown level masks (the safe side)
        with self._mu:
            runs = sorted(self.runs.values(), key=lambda r: r.meta.get("created_wall", 0.0), reverse=True)[:200]
        rows = []
        for run in runs:
            with run.lock:
                view = lr.view_model(run.runner)
            rows.append(list_item(view, privacy))
        # 5.3 FX1: said on the Loops page while the state file can't be read (every start is refused until repaired)
        note = STATE_UNREADABLE_LINE if getattr(self.l, "state_unreadable", False) else None
        return {"ok": True, "loops": rows, "state_note": note}

    def detail(self, body) -> dict:
        if not isinstance(body, dict) or set(body) - {"run_id", "privacy"} or "run_id" not in body:
            raise WiringError(400, "invalid request", "The request was not understood.")
        privacy = _privacy(body)
        run = self._get(body["run_id"])
        with run.lock:
            view = lr.view_model(run.runner)
            if privacy != "off":  # S-3: the loop's goal is free text: masked at semi and full (its name is a label)
                view["loop"]["goal"] = None
            for row in view["chart"]["ceilings"]:  # 5.2 D4: a free check's name is the user's own words (plan §11,
                if privacy != "off":  # as declared slice names): at semi and full the line says "free check N" only
                    row["name"] = None
            named_slices(view, privacy)  # 5.2 D5: declared slice names at privacy off only
            diffs = dict(run.meta.get("diffs") or {})
            meta = {"repo": run.meta.get("repo_name") if privacy != "full" else None, "pin_commit": run.meta["pin"]}
            mirror = run.meta.get("ref_mirror") if run.meta.get("ref_mirror") in MIRRORS else "unknown"
            active = run.runner._version(run.runner.s["active"])
            active_number, active_commit = int(active["number"]), active["commit"]
            repo = Path(run.meta["repo_path"])
        for card in [view["card"], *view["superseded"]]:
            if card is not None:
                card["diff"] = diffs.get(card["commit"])
                card["patch"] = None
        card = view["card"]
        if card is not None and privacy == "off":  # the harness text is the user's own rules: never under privacy
            card["patch"] = self._patch(repo, active_number, active_commit, card["commit"])
        hygiene = self._hygiene(run.meta.get("repo_id"), run.meta["pin_hash"], run.runner.spec)  # 5.2 D6
        view["story"]["advice"] = [*view["story"]["advice"],
                                   *lr.worn_advice(run.run_id, hygiene, run.runner.spec.item_noun_plural)]
        promotion = self.promotion_view(run.meta.get("repo_id"), privacy)  # 5.2 D3: go-live, shadow and revert
        if promotion is not None:  # the ref against the record (M1): "differs" when an agent moved it
            mirror = promotion["ref"]
        return {"ok": True, **view, "meta": meta, "ref_mirror": mirror,
                "lineage": self._lineage_flags(run.meta.get("repo_id")),  # 5.2 D1: "history incomplete"
                "promotion": promotion,
                "outer": self._outer_record(run.meta.get("repo_id"), run.run_id),  # 5.2 D4: what was recorded
                "ab": self._ab_record(run.meta.get("repo_id"), run.runner.spec.direction),  # 5.2 D5: A/B (detail level)
                "hygiene": hygiene}  # 5.2 D6: the look warning (summary: its line) and the segments (detail)

    def _ab_record(self, repo_id, direction: str = "max") -> dict | None:
        """5.2 D5: the repo's A/B view, or None when its history can't be read (then no A/B is offered)."""
        if not agents_hash(repo_id):
            return None
        with self._lineage_mu:
            store = self._lineage_store(repo_id) if lineage.file_stem(repo_id) else None
        return None if store is None else self.ab_view(repo_id, store, direction)

    # --- 5.2 D4: the outer loop's record and "what I did next" (plan §7) ---------------------------------------------------
    def _outer_record(self, repo_id, run_id: str | None) -> dict:
        """The run's (or the repo's) recorded free checks and advice, each with what the user did next (None: not said
        yet); {"recorded": False, ...} when the history can't be read. Numbers and fixed labels only, at every level."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id) if lineage.file_stem(repo_id) else None
            if store is None:
                return {"recorded": False, "ceilings": [], "advice": [], "actions": list(loop_gates.NEXT_ACTIONS)}
            view = lineage.outer_view(store, run_id)
        return {"recorded": True, **{k: v[-MAX_OUTER_VIEW:] for k, v in view.items()},
                "actions": list(loop_gates.NEXT_ACTIONS)}

    def next_action(self, body) -> dict:
        """POST {run_id, advice_id, action}: what the user did next after one piece of advice, from the fixed list only
        (loop_gates.NEXT_ACTIONS: never free text), linked to that advice as the lineage recorded it. An app route (the
        app's own signature; no Hello: it changes nothing in any loop, only a record). One per advice. Not reachable from
        an agent's own channels (not a launch request key, not a hook ingest event type, not a desk command); the app key
        is not a barrier (AS: accepted as app-key only, plan §13)."""
        if not isinstance(body, dict) or set(body) != {"run_id", "advice_id", "action"}:
            raise WiringError(400, "invalid request", "The request was not understood.")
        action, advice_id = body["action"], body["advice_id"]
        if not isinstance(action, str) or action not in loop_gates.NEXT_ACTIONS:
            raise WiringError(400, "not an option", "That is not one of the fixed next steps.")
        if not isinstance(advice_id, str) or not lr.ADVICE_ID_RX.fullmatch(advice_id):
            raise WiringError(400, "invalid request", "That is not an advice id.")
        run = self._get(body["run_id"])
        repo_id = run.meta.get("repo_id")
        with self._lineage_mu:
            store = self._lineage_store(repo_id)
            if store is None:
                raise WiringError(409, "no history", "This loop's history can't be read, so nothing was recorded.")
            shown = store.advice.get(advice_id)
            if shown is None or shown["run_id"] != run.run_id:
                raise WiringError(404, "unknown advice", "That advice is not in this loop run's history.")
            if shown["action"] is not None:
                raise WiringError(409, "already recorded", "What you did next after that advice is already recorded.")
            events = [("next_action", self._now(), {"advice_id": advice_id, "run_id": run.run_id, "action": action})]
            try:  # (review 5: a line the fold would refuse is a refusal, not a failed write: nothing is marked)
                probe = copy.deepcopy(store)
                for etype, at, data in events:
                    lineage._apply_checked(probe, etype, at, data)
            except lineage.LineageError:
                raise WiringError(409, "not recorded", "That can't be recorded for this advice.") from None
            try:
                data, seq, last = lineage.to_append(store, events)
                self._lineage_append(self._lineage_path(repo_id), data)
                lineage.advance(store, events, seq, last)
                self._lineage_head(repo_id, store)
            except Exception:  # noqa: BLE001 - nothing is recorded without its line
                self.counts["lineage_errors"] += 1
                self._mark_incomplete(repo_id)
                self._lineage.pop(self._history_id(repo_id), None)
                logger.warning("loop lineage: a next-action line could not be written")
                raise WiringError(503, "history write failed", "It could not be recorded. Try again.") from None
        return {"ok": True, "run_id": run.run_id, "advice_id": advice_id, "action": action}

    # --- 5.2 D1: the lineage and timeline read routes (numbers, hashes and fixed labels only) -----------------------------
    def _lineage_flags(self, repo_id) -> dict:
        with self._lineage_mu:
            readable = self._lineage_store(repo_id) is not None if lineage.file_stem(repo_id) else False
            marker = self._lineage_path(repo_id, INCOMPLETE_SUFFIX)
            try:
                marked = marker is not None and os.path.isfile(marker)
            except OSError:
                marked = False
            return {"readable": readable, "history_incomplete": self._history_id(repo_id) in self._lineage_incomplete or marked
                    or self._lineage_ready is False}

    def _repo_known(self, repo_id) -> bool:
        """A repo the lineage routes answer for: listed in Settings, or one whose history is on disk (a repo removed from
        Settings keeps its history)."""
        if not agents_hash(repo_id):
            return False
        if self.l.settings().repo(repo_id) is not None:
            return True
        path = self._lineage_path(repo_id)
        return path is not None and os.path.lexists(path)

    def lineage(self, body) -> dict:
        """POST {repo, privacy}: one repo's lineage. Entries newest first (at most LINEAGE_ANSWER_ENTRIES and
        LINEAGE_ANSWER_BYTES; the rest counted in `truncated`), the same-rules groups, the active id (None: not
        recorded), archive counts and the flags. Every field is a number, a hash or a fixed label, at every privacy
        level (plan §11: nothing here is hidden at semi or full)."""
        if not isinstance(body, dict) or set(body) - {"repo", "privacy"} or "repo" not in body:
            raise WiringError(400, "invalid request", "The request was not understood.")
        privacy = _privacy(body)
        repo_id = body["repo"]
        if not isinstance(repo_id, str) or not agents_hash(repo_id):
            raise WiringError(400, "invalid request", "That is not a repository id.")
        if not self._repo_known(repo_id):
            raise WiringError(404, "unknown repo", "No such loop repository.")
        with self._lineage_mu:
            store = self._lineage_store(repo_id)
            flags = self._lineage_flags(repo_id)
            if store is None:
                return {"ok": True, "format": lineage.FORMAT, "repo": repo_id, **flags, "entries": [],
                        "same_rules": [], "active": None, "next_number": None, "archives": [], "archived_count": 0,
                        "total_entries": 0, "truncated": 0}
            entries = sorted(store.entries.values(), key=lambda e: e["created_seq"], reverse=True)
            # 5.2 SF2: from the whole record, before the answer is cut (FX1: archived runs counted too)
            ordinals = timed_run_ordinals(entries, store.archived_run_starts)
            views = [lineage.entry_view(e, ordinals) for e in entries[:LINEAGE_ANSWER_ENTRIES]]
            answer = {"ok": True, "format": lineage.FORMAT, "repo": repo_id, **flags, "entries": views,
                      "same_rules": store.same_rules(), "active": store.active, "next_number": store.next_number(),
                      "archives": [{"archive": i + 1, "count": a["count"]} for i, a in enumerate(store.archives)],
                      "archived_count": store.archived_count, "total_entries": len(store.entries), "truncated": 0}
        answer["promotion"] = self.promotion_view(repo_id, privacy)  # 5.2 D3: what can go live, shadow or be put back
        answer["shadow_results"] = answer_results(store)[-MAX_PROMOTION_VIEW * 5:]
        with self._lineage_mu:  # 5.2 D4: the repo's free checks and advice with what was done next (stage 6.3 reads it)
            outer = lineage.outer_view(store)
        answer["outer"] = {k: v[-MAX_OUTER_VIEW:] for k, v in outer.items()}
        base = len(json.dumps({**answer, "entries": []}, separators=(",", ":")))
        answer["entries"] = _fit(views, LINEAGE_ANSWER_BYTES - base, LINEAGE_ANSWER_NODES)
        answer["truncated"] = answer["total_entries"] - len(answer["entries"])
        return answer

    def timeline(self, body) -> dict:
        """POST {privacy}: across repos, each loop's versions (newest TIMELINE_VERSIONS), approvals and stops over time
        with its active line; spend per day (UTC) from the versions' costs, and each kept run's whole spend (setup and
        unnumbered tries are charged to no version). The loop's name is a label; its goal
        (free text) only at privacy off (S-3); the repo's name as in detail (off and semi)."""
        if not isinstance(body, dict) or set(body) - {"privacy"}:
            raise WiringError(400, "invalid request", "The request was not understood.")
        privacy = _privacy(body)
        with self._mu:
            runs = sorted(self.runs.values(), key=lambda r: float(r.meta.get("created_wall") or 0.0))
        repos: dict[str, dict] = {}
        run_spend: list[dict] = []  # D1 review 6: each kept run's whole spend (setup and unnumbered tries included)
        for run in runs:  # the newest kept run names the loop and holds the stops
            with run.lock:
                s = run.runner.s
                repo_id = run.meta.get("repo_id")
                if not agents_hash(repo_id):
                    continue
                item = repos.setdefault(repo_id, {"stops": []})
                spent = s["spent"] if lineage._num(s["spent"]) else None
                created = run.meta.get("created_wall")
                run_spend.append({"repo": repo_id, "run_id": run.run_id, "usd": spent,
                                  "at": float(created) if lineage._num(created) else None})
                item["name"] = run.runner.spec.name
                path = run.meta.get("repo_path")  # 5.2 D2 review 2: the task, for the transfer view (never served)
                item["task"] = lineage.task_key(run.runner.spec.name, run.meta.get("repo_name"),
                                                Path(path).name if isinstance(path, str) else None)
                item["goal"] = run.runner.spec.goal if privacy == "off" else None
                item["repo_name"] = run.meta.get("repo_name") if privacy != "full" else None
                if s["stopped_at"] is not None:
                    item["stops"].append({"at": s["stopped_at"], "run_id": run.run_id, "reason": s["stop_reason"]})
        try:
            with os.scandir(self._lineage_dir()) as names:
                stems = sorted(p.name[:-len(".jsonl")] for p in names if re.fullmatch(r"[0-9a-f]{16}\.jsonl", p.name))
        except OSError:
            stems = []
        for stem in stems:
            repos.setdefault("h:" + stem, {"stops": []})
        loops_out, spend = [], {}
        stores: dict = {}  # 5.2 D2: every repo's store, for the transfer view (one repo is one task)
        for repo_id in sorted(repos):
            info = repos[repo_id]
            with self._lineage_mu:
                store = self._lineage_store(repo_id)
                flags = self._lineage_flags(repo_id)
                if store is not None:
                    stores[repo_id] = store
                versions, approvals, active_line = [], [], []
                if store is not None:
                    for e in sorted(store.entries.values(), key=lambda e: e["created_seq"]):
                        for a in e["appearances"]:
                            at = a["proposed_at"] if lineage._num(a["proposed_at"]) else None
                            cost = a["cost_usd"] if lineage._num(a["cost_usd"]) else None
                            versions.append({"id": e["id"], "number": a["number"], "at": at, "state": e["state"],
                                             "run_id": a["run_id"] if a["run_id"] != lineage.NOT_RECORDED else None,
                                             "cost_usd": cost})  # fix round 11: U3 groups by the viewer's day
                            if at is not None and cost:
                                day = time.strftime("%Y-%m-%d", time.gmtime(at))
                                spend[day] = spend.get(day, 0.0) + cost
                            if a["status"] == "approved":
                                approvals.append({"id": e["id"], "number": a["number"], "run_id": a["run_id"],
                                                  "at": a["decided_at"]})
                    live = None  # 5.2 SF2: the version live now (None once it left active with no successor yet)
                    for etype, at, data in store.events:
                        if etype == "state.changed" and data["state"] != "active" and data["id"] == live:
                            live = None
                        if etype == "state.changed" and data["state"] == "active":
                            if data["id"] == live:
                                continue  # 5.2 SF2: the same live version again (its record changed): no new point
                            live = data["id"]
                            entry = store.entries.get(data["id"])
                            numbers = sorted({a["number"] for a in entry["appearances"]}) if entry else []
                            active_line.append({"id": data["id"], "number": numbers[0] if numbers else None, "at": at})
            total = len(versions)
            loops_out.append({"repo": repo_id, "name": info.get("name"), "goal": info.get("goal"),
                              "repo_name": info.get("repo_name"), **flags, "active": store.active if store else None,
                              "versions": versions[-TIMELINE_VERSIONS:], "versions_total": total,
                              "versions_truncated": max(0, total - TIMELINE_VERSIONS), "approvals": approvals[-500:],
                              "stops": info["stops"][-200:], "active_line": active_line[-500:]})
        answer = {"ok": True, "format": lineage.FORMAT, "loops": loops_out,
                  "version_spend_by_day": [{"day": d, "usd": round(v, 6)} for d, v in sorted(spend.items())][-400:],
                  "run_spend": run_spend[-MAX_RUNS_KEPT * 4:]}
        with self._lineage_mu:
            # 5.2 D2: per derived kind, "unproven" until 2 tasks gain (a repo with no kept run has no task: not counted)
            answer["transfer"] = lineage.transfer_view(stores, {r: repos[r].get("task") for r in stores})
        while len(json.dumps(answer, separators=(",", ":"))) > LINEAGE_ANSWER_BYTES \
                and any(len(x["versions"]) > 1 for x in loops_out):  # the oldest versions go first, counted
            for x in loops_out:
                x["versions"] = x["versions"][len(x["versions"]) // 2:]
                x["versions_truncated"] = x["versions_total"] - len(x["versions"])
        return answer

    def _patch(self, repo: Path, active_number: int, active_commit: str, commit: str) -> dict | None:
        """S5 item 2: the waiting card's harness diff against the active version at the time of the request, cut at
        MAX_PATCH_LINES or MAX_PATCH_BYTES; cached per (active, candidate) commit pair. None when git could not give it
        (not cached: a later read tries again)."""
        key = (active_commit, commit)
        got = self._patches.get(key)
        if got is None:
            done = harness_diff(self.loop_git, repo, active_commit, commit, MAX_PATCH_LINES, MAX_PATCH_BYTES)
            if done is None:
                return None
            got = {"text": done[0], "cut": done[1]}
            self._patches.put(key, got)
        return {**got, "against_version": active_number}

    # --- guided setup ------------------------------------------------------------------------------------------------------------
    def options(self, body) -> dict:
        if not isinstance(body, dict) or set(body) - {"privacy"}:
            raise WiringError(400, "invalid request", "The request was not understood.")
        privacy = _privacy(body)
        settings = self.l.settings()
        busy = {r.meta["repo_id"] for r in self.running()}
        repos = []
        for repo in settings.repos:
            name = goal = noun = problem = approved = None
            spec, problem = self._spec_at(Path(repo.path), "HEAD")
            if spec is not None:
                # 5.2 SF2 (S-3 in the collector): the goal is free text, shown only at privacy off (plan §11)
                name, goal, noun = spec.name, spec.goal if privacy == "off" else None, spec.item_noun_plural
                approved = self._approved_view(self._approved(repo))  # S5 start-from
                if repo.id in busy:
                    problem = "A loop is already running on this repository."
                else:
                    problem = self._no_room_problem(repo, spec)  # FX1 fix round (E3)
            repos.append({"id": repo.id, "name": name, "goal": goal, "noun_plural": noun, "problem": problem,
                          "approved": approved,
                          "default_repeats": spec.default_repeats if spec is not None else 1})  # 5.2 DR
        return {"ok": True, "repos": repos,
                "bounds": {**{k: [v[0], v[1]] for k, v in BOUNDS.items()}, "repeats": [1, loop_gates.MAX_REPEATS]},
                "models": {"proposer": sorted(loops.LOOP_MODELS), "eval": sorted(loops.LOOP_MODELS)},
                "loop_wall_s": settings.loop_wall_s}

    def _no_room_problem(self, repo, spec: loops.LoopSpec) -> str | None:
        if getattr(self.l, "state_unreadable", False):  # 5.2 DF-A: said before any launch is prepared
            return STATE_UNREADABLE
        if self._history_refused(repo.id):  # 5.2 DF-A fix round (S2)
            return HISTORY_UNREADABLE
        return self._no_room_problem_at_pin(repo, spec)

    def _no_room_problem_at_pin(self, repo, spec: loops.LoopSpec) -> str | None:
        """FX1 fix round (E3): the repo's problem in the launch options when its newest commit's grader pin has no room
        for even the smallest launch (R = 1: its setup's look and one try's), in the refusal's own words; else None."""
        commits = self._commits(Path(repo.path))
        if not commits:
            return None
        try:
            pin_hash = self._pin_summary(Path(repo.path), commits[0][0], self.pins.get(repo.id)).tree_hash
        except WiringError:  # (the pin step itself says what is wrong with the grader; the options say nothing more)
            return None
        cap = loop_gates.unseen_cap(spec.splits["holdout"], spec.look_limits)
        # 5.2 BR: when some version of this repo is stored under this pin, its data now and R = 1, a launch from it would
        # need one try's look only (the start isn't chosen yet: the summary before Hello then checks the exact key)
        approved = self._approved(repo)
        starts = {h for h in (self._harness_hashes(Path(repo.path), [commits[0][0]])[commits[0][0]],
                              approved["hash"] if approved is not None else None) if h is not None}
        reused = self._may_reuse(repo.id, pin_hash, spec, starts)
        try:
            _unseen_room_or_refuse(self._holdout_looks(repo.id, pin_hash), loop_gates.launch_looks(1, reused), cap,
                                   REUSE_WHAT if reused else LAUNCH_WHAT, spec.item_noun_plural)
        except WiringError as refused:
            return L._ascii_line(refused.message, 200)
        return None

    def _spec_at(self, repo: Path, ref: str) -> tuple:
        done = self.l.git(repo, ["show", "--no-textconv", "--end-of-options", f"{ref}:loop.json"])
        if done.code != 0:
            return None, "No loop.json at HEAD: start the repository from the loop template (tools/new_loop.py)."
        try:
            return loops.parse_loop_spec(done.out), None
        except loops.LoopError as exc:
            return None, L._ascii_line(f"loop.json is not valid: {exc}", 200)

    def _commits(self, repo: Path) -> list[tuple[str, int]]:
        found: list[tuple[str, int]] = []
        done = self.l.git(repo, ["log", f"--max-count={MAX_COMMITS}", "--format=%H %ct", "HEAD", "--"])
        lines = done.out.decode("ascii", "replace").split("\n") if done.code == 0 else []
        tip = self.l.git(repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ACTIVE_REF}^{{commit}}"])
        if tip.code == 0:
            active = tip.out.decode("ascii", "replace").strip()
            if L.COMMIT_RX.fullmatch(active):
                stamp = self.l.git(repo, ["show", "-s", "--format=%H %ct", active, "--"])
                lines += stamp.out.decode("ascii", "replace").split("\n") if stamp.code == 0 else []
        for line in lines:
            parts = line.strip().split(" ")
            if len(parts) == 2 and L.COMMIT_RX.fullmatch(parts[0]) and parts[1].isdigit() \
                    and parts[0] not in [c for c, _t in found]:
                found.append((parts[0], int(parts[1])))
        return found[:MAX_COMMITS + 1]

    # --- S5 start-from: the approved version, the pin labels and the start commit ---------------------------------------------
    def _batch(self, repo: Path, names: list[str], contents: bool) -> list | None:
        """One `git cat-file --batch(-check)` over `names` with the no-hooks loop git runner: per name (oid, type, data)
        or None (missing); None for the whole call when git failed or answered in another shape."""
        if not names:
            return []
        done = self.loop_git(repo, [*loops.GIT_GLOBAL, *NO_HOOKS, "cat-file", "--batch" if contents else "--batch-check"],
                             stdin="".join(f"{n}\n" for n in names).encode("ascii"))
        if getattr(done, "code", 1) != 0 or getattr(done, "complete", False) is not True or getattr(done, "refusal", None):
            return None
        return parse_cat_batch(getattr(done, "out", b"") or b"", len(names), contents)

    def _cache(self, store: dict, repo: Path, size: int) -> dict:
        cache = store.setdefault(L._norm_path(str(repo)), {})
        if len(cache) + size > MAX_OIDS_CACHED:
            cache.clear()
        return cache

    def _harness_oids(self, repo: Path, commits: list[str]) -> dict[str, str | None]:
        """Each commit's harness/ git tree oid (None: no harness/ tree, or unread): only the tree object the start commit
        takes and its read-back. Labels, the default and the start number compare harness version hashes instead
        (_harness_hashes, fix round L3)."""
        want = [c for c in dict.fromkeys(commits) if isinstance(c, str) and L.COMMIT_RX.fullmatch(c)]
        cache = self._cache(self._oids, repo, len(want))
        missing = [c for c in want if c not in cache]
        got = self._batch(repo, [f"{c}:harness" for c in missing], contents=False)
        for c, item in zip(missing, got or []):
            cache[c] = item[0] if item is not None and item[1] == "tree" and L.COMMIT_RX.fullmatch(item[0]) else None
        return {c: cache.get(c) for c in commits}

    def _harness_hashes(self, repo: Path, commits: list[str]) -> dict[str, str | None]:
        """S5 fix round L3: each commit's harness version hash exactly as the export computes it (loops.harness_tree_hash:
        the paths under harness/ and the sha256 of each file's bytes; modes never count), read from git objects alone
        (cat-file --batch, no files written), so the labels and the start number use ONE mapping: the known versions'
        stored tree_hash. None where the export would refuse (no harness/, a link or a submodule, an unsafe or
        case-colliding path, an `export-` attribute in a harness .gitattributes) or git could not answer (not cached)."""
        want = [c for c in dict.fromkeys(commits) if isinstance(c, str) and L.COMMIT_RX.fullmatch(c)]
        cache = self._cache(self._hashes, repo, len(want))
        missing = [c for c in want if c not in cache]
        if missing:
            got = self._git_harness_hashes(repo, missing)
            if got is not None:
                cache.update(got)
        return {c: cache.get(c) for c in commits}

    def _git_harness_hashes(self, repo: Path, commits: list[str]) -> dict[str, str | None] | None:
        files: dict[str, list[tuple[str, str]]] = {c: [] for c in commits}
        bad: set[str] = set()
        queue = [(c, "", f"{c}:harness") for c in commits]
        for _depth in range(MAX_TREE_DEPTH):
            if not queue:
                break
            got = self._batch(repo, [name for _c, _p, name in queue], contents=True)
            if got is None:
                return None
            later = []
            for (c, prefix, _name), item in zip(queue, got):
                entries = parse_tree_object(item[2], len(item[0]) // 2) if item is not None and item[1] == "tree" \
                    else None
                if entries is None:
                    bad.add(c)
                    continue
                for mode, name, oid in entries:
                    if mode == "40000":
                        later.append((c, f"{prefix}{name}/", oid))
                    elif mode in loops.REGULAR_MODES:
                        files[c].append((f"{prefix}{name}", oid))
                    else:  # a link (120000) or a submodule (160000): the export refuses it
                        bad.add(c)
            queue = [x for x in later if x[0] not in bad]
        bad.update(c for c, _p, _n in queue)  # deeper than MAX_TREE_DEPTH: unknown
        blobs = sorted({oid for c in commits if c not in bad for _p, oid in files[c]})
        datas = self._batch(repo, blobs, contents=True)
        if datas is None:
            return None
        content = {oid: item[2] for oid, item in zip(blobs, datas) if item is not None and item[1] == "blob"}
        out: dict[str, str | None] = {}
        for c in commits:
            entries = files[c]
            folded = [path.casefold() for path, _oid in entries]
            if c in bad or not entries or any(oid not in content for _p, oid in entries) \
                    or len(folded) != len(set(folded)) \
                    or any(not loops.safe_rel_path(f"harness/{path}") for path, _oid in entries) \
                    or any(path.rsplit("/", 1)[-1] == ".gitattributes" and b"export-" in content[oid].lower()
                           for path, oid in entries):
                out[c] = None
                continue
            try:
                out[c] = loops.tree_hash_entries((path, content[oid]) for path, oid in entries)
            except loops.LoopError:
                out[c] = None
        return out

    def _baselines_at(self, repo: Path, commits: list[str]) -> dict[str, str | None]:
        """The eval baseline each commit's loop.json names (a commit id or "initial"; None: no valid loop.json)."""
        want = [c for c in dict.fromkeys(commits) if isinstance(c, str) and L.COMMIT_RX.fullmatch(c)]
        cache = self._cache(self._baselines, repo, len(want))
        missing = [c for c in want if c not in cache]
        got = self._batch(repo, [f"{c}:loop.json" for c in missing], contents=True)
        for c, item in zip(missing, got or []):
            baseline = None
            if item is not None and item[1] == "blob":
                try:
                    baseline = loops.parse_loop_spec(item[2]).baseline
                except loops.LoopError:
                    baseline = None
            cache[c] = baseline
        return {c: cache.get(c) for c in commits}

    def _subject(self, repo: Path, commit: str) -> str | None:
        cache = self._cache(self._subjects, repo, 1)
        if commit not in cache:
            done = self.loop_git(repo, [*loops.GIT_GLOBAL, *NO_HOOKS, "show", "-s", "--no-show-signature", "--format=%s",
                                        commit, "--"])
            if getattr(done, "code", 1) != 0 or getattr(done, "complete", False) is not True:
                return None
            cache[commit] = (getattr(done, "out", b"") or b"").decode("utf-8", "replace").strip().split("\n", 1)[0] or None
        return cache[commit]

    def _unseen_of(self, repo_id: str, commit: str) -> float | None:
        """The unseen mean recorded for the version at `commit` (the newest run that scored it), else None."""
        with self._mu:
            runs = sorted((r for r in self.runs.values() if r.meta.get("repo_id") == repo_id),
                          key=lambda r: r.meta.get("created_wall", 0.0), reverse=True)
        for run in runs:
            with run.lock:
                for v in run.runner.s["versions"].values():
                    score = v["scores"]["holdout"]
                    if v["commit"] == commit and score is not None:
                        return float(score)
        return None

    def _approved(self, repo: "L.Repo") -> dict | None:
        """The ACTIVE version as the dashboard's record holds it (5.2 D3, M1: never the mc-loop/active ref, which any
        agent in the loop repo can move; a ref that differs is never the default start) with a harness/ tree: {commit,
        version (its number, or None), unseen (its recorded unseen mean, or None), oid (its harness/ git tree, for the
        start commit), hash (its harness version hash, or None when the export would refuse it)}; None without one."""
        path = Path(repo.path)
        with self._lineage_mu:
            store = self._lineage_store(repo.id)
            entry = store.entries.get(store.active) if store is not None and store.active is not None else None
            commit = entry["commit"] if entry is not None else ""
            numbers = sorted(a["number"] for a in entry["appearances"]) if entry is not None else []
        if not L.COMMIT_RX.fullmatch(commit):
            return None
        oid = self._harness_oids(path, [commit])[commit]
        if oid is None:
            return None
        with self._mu:
            known = list(self.versions.get(repo.id, []))
        number = numbers[0] if numbers else next((v["number"] for v in known if v["commit"] == commit), None)
        return {"commit": commit, "version": number, "unseen": self._unseen_of(repo.id, commit), "oid": oid,
                "hash": self._harness_hashes(path, [commit])[commit]}

    def _rules_of(self, repo: "L.Repo", digest: str | None, approved: dict | None) -> tuple[str, str]:
        """What a harness version hash matches: (the label words, the summary's short words). The approved version first,
        then the first start version ever recorded (the original rules), then another known version, all by the stored
        tree_hash: the same mapping as the start number (fix round L3)."""
        if digest is None:
            return "rules: unknown", "unknown"
        if approved is not None and digest == approved["hash"]:
            n, unseen = approved["version"], approved["unseen"]
            name = f"v{n}" if n is not None else "the approved version"
            extra = f"approved, {unseen:.3f} unseen" if unseen is not None else "approved"
            return f"rules = {name} ({extra})", f"approved version {n}" if n is not None else "the approved version"
        with self._mu:
            known = list(self.versions.get(repo.id, []))
        if known and known[0]["tree_hash"] == digest:
            return "original rules", "original"
        same = sorted(v["number"] for v in known if v["tree_hash"] == digest)
        if same:
            return f"rules = v{same[0]}", f"version {same[0]}"
        return "rules: new", "new"

    def _grader_of(self, repo: Path, baseline: str | None, privacy: str) -> str:
        """The grader's words: the eval baseline its loop.json names, by the baseline commit's subject (first words, privacy
        off only, as the commit subjects elsewhere) or its first 7 characters."""
        if baseline is None:
            return "grader: unknown"
        if baseline == loops.BASELINE_INITIAL:
            return "grader: eval baseline initial"
        subject = self._subject(repo, baseline) if privacy == "off" else None
        if not subject or PATH_LIKE.search(subject):  # fix round L5: never a file name, so never a path-like subject
            return f"grader: eval baseline {baseline[:7]}"
        words = subject.split()
        name = " ".join(words[:LABEL_WORDS]) + ("..." if len(words) > LABEL_WORDS else "")
        return f"grader: eval baseline {baseline[:7]} ({L._ascii_line(name, 80)})"

    def _pin_options(self, repo: "L.Repo", commits: list[str], privacy: str) -> tuple[dict | None, list[dict]]:
        """The approved version and, per pin option: its label and whether its harness/ tree is the approved version's."""
        path = Path(repo.path)
        approved = self._approved(repo)
        hashes = self._harness_hashes(path, commits)
        baselines = self._baselines_at(path, commits)
        out = []
        for c in commits:
            rules, _short = self._rules_of(repo, hashes[c], approved)
            same = None if approved is None else (hashes[c] is not None and hashes[c] == approved["hash"])
            out.append({"commit": c, "label": f"{rules}; {self._grader_of(path, baselines[c], privacy)}",
                        "same_as_approved": same, "hash": hashes[c]})
        return approved, out

    @staticmethod
    def _default_start(approved: dict | None, option: Mapping) -> str:
        """"approved" when an approved version exists whose rules export and differ from the pin's, else "pin"."""
        return "approved" if approved is not None and approved["hash"] is not None \
            and option["same_as_approved"] is False else "pin"

    @staticmethod
    def _approved_view(approved: dict | None) -> dict | None:
        return None if approved is None else {k: approved[k] for k in ("commit", "version", "unseen")}

    def _make_start(self, repo: Path, pin: str, approved: dict) -> str:
        """The start commit: the pin's tree with harness/ replaced by the approved version's harness/ tree object, the pin
        as its parent, the snapshot identity; plumbing only (ls-tree, mktree, commit-tree), so main, HEAD, the index and the
        working tree are never touched. No ref yet: that comes after Hello (commit)."""
        git = self.loop_git
        refused = WiringError(409, "start refused", "The start commit could not be made. Nothing was started.")
        listed = git(repo, [*loops.GIT_GLOBAL, *NO_HOOKS, "ls-tree", "-z", "--full-tree", pin])
        if getattr(listed, "code", 1) != 0 or getattr(listed, "complete", False) is not True:
            raise refused
        entries = [e for e in listed.out.split(b"\0") if e and e.partition(b"\t")[2] != b"harness"]
        entries.append(f"040000 tree {approved['oid']}\tharness".encode("ascii"))
        made = git(repo, [*loops.GIT_GLOBAL, *NO_HOOKS, "mktree", "-z"], stdin=b"\0".join(entries) + b"\0")
        tree = made.out.decode("ascii", "replace").strip() if getattr(made, "code", 1) == 0 else ""
        if not L.COMMIT_RX.fullmatch(tree):
            raise refused
        rules = f"version {approved['version']}" if approved["version"] is not None else "the approved version"
        done = git(repo, [*loops.GIT_GLOBAL, *L.SNAPSHOT_IDENTITY, "commit-tree", tree, "-p", pin, "-m",
                          f"Mission Control: loop start (pin {pin[:7]}, rules from {rules})"])
        commit = done.out.decode("ascii", "replace").strip() if getattr(done, "code", 1) == 0 else ""
        if not L.COMMIT_RX.fullmatch(commit):
            raise refused
        if self._harness_oids(repo, [commit])[commit] != approved["oid"]:  # read back: harness/ is the approved tree
            raise refused
        return commit

    def _start_ref_state(self, run: LoopRun) -> str:
        """A run that started from a start commit: "ok" (its run-scoped ref points at the recorded commit), "moved" (the
        ref is missing, or points at another commit) or "unknown" (git could not say: a lock, a timeout, a refusal; fix
        round M2: never read as moved)."""
        ref, commit = run.meta.get("start_ref"), run.meta.get("start_commit")
        if ref is None:
            return "ok"
        tip = self.loop_git(Path(run.meta["repo_path"]), [*loops.GIT_GLOBAL, *NO_HOOKS, "rev-parse", "--verify", "--quiet",
                                                          "--end-of-options", ref])
        code, refusal = getattr(tip, "code", None), getattr(tip, "refusal", None)
        out = (getattr(tip, "out", b"") or b"").decode("ascii", "replace").strip()
        if refusal or getattr(tip, "complete", True) is not True:
            return "unknown"
        if code == 0 and L.COMMIT_RX.fullmatch(out):
            return "ok" if out == commit else "moved"
        if code == 1 and not out:  # --verify --quiet: no such ref
            return "moved"
        return "unknown"

    def _stop_moved_start(self, run: LoopRun, commands: list) -> None:
        """(the run's lock held) The start ref moved or went: nothing new starts, and the loop stops with the alert."""
        run.meta["start_ref_state"], run.meta["alert"] = "differs", True
        self.counts["start_ref_differs"] += 1
        run.snapshot()
        self._run_no_starts(run, commands)
        self._run_no_starts(run, run.runner.handle(lr.StopRequested(), self._now(), self._slots))

    def _check_start_ref(self, run: LoopRun, commands: list) -> bool:
        """(the run's lock held) The restart's and the tick's check; True when the loop goes on (ok, or unknown: checked
        again on the next tick)."""
        state = self._start_ref_state(run)
        if state == "moved":
            self._stop_moved_start(run, commands)
            return False
        if state == "unknown":
            run.meta["start_ref_state"] = "unchecked"
            self.counts["start_ref_unchecked"] += 1
        elif run.meta.get("start_ref_state") == "unchecked":
            run.meta.pop("start_ref_state")
        return True

    def _remove_start_ref(self, run: LoopRun) -> None:
        """Fix round L6: a run that ended drops its own run-scoped start ref, only when it still points at the recorded
        commit (update-ref -d with that expected oid; a moved ref is left alone and reported)."""
        ref, commit = run.meta.get("start_ref"), run.meta.get("start_commit")
        if ref is None or run.meta.get("start_ref_state") in ("differs", "removed") \
                or ref != START_REF.format(run_id=run.run_id):
            return
        done = self.loop_git(Path(run.meta["repo_path"]), [*loops.GIT_GLOBAL, *NO_HOOKS, "update-ref", "-m",
                                                           "Mission Control: loop ended", "-d", ref, commit])
        run.meta["start_ref_state"] = "removed" if getattr(done, "code", 1) == 0 else "kept"

    def _repo(self, repo_id) -> "L.Repo":
        settings = self.l.settings()
        repo = settings.repo(repo_id) if isinstance(repo_id, str) else None
        if repo is None:
            raise WiringError(404, "unknown repo", "That launch repository is not listed in Settings -> Launch & "
                                                   "approvals.")
        return repo

    def pin(self, body) -> dict:
        if not isinstance(body, dict) or set(body) - {"repo", "commit", "privacy"} or "repo" not in body:
            raise WiringError(400, "invalid request", "The request was not understood.")
        privacy = _privacy(body)
        repo = self._repo(body["repo"])
        commits = self._commits(Path(repo.path))
        if not commits:
            raise WiringError(409, "no commits", "The repository has no commits to pin.")
        commit = body.get("commit") or commits[0][0]
        if commit not in [c for c, _t in commits]:
            raise WiringError(400, "not an option", "That commit is not one the pin may name.")
        spec, problem = self._spec_at(Path(repo.path), commit)
        if spec is None:
            raise WiringError(409, "no loop", problem or "No loop.json at that commit.")
        last = self.pins.get(repo.id)
        summary = self._pin_summary(Path(repo.path), commit, last)
        now = self._now()
        approved, labels = self._pin_options(repo, [c for c, _t in commits], privacy)
        chosen = next(x for x in labels if x["commit"] == commit)
        headrooms = {"pin": self._known_headroom(repo.id, summary.tree_hash, chosen["hash"], spec),
                     "approved": None if approved is None or approved["hash"] is None or chosen["same_as_approved"]
                     else self._known_headroom(repo.id, summary.tree_hash, approved["hash"], spec)}
        pin_looks = self._holdout_looks(repo.id, summary.tree_hash)
        cap = loop_gates.unseen_cap(spec.splits["holdout"], spec.look_limits)
        unseen_room = {"looks": pin_looks, "cap": cap,  # FX1 fix round (E3): the room in tries at each R, before Hello
                       "tries": {str(r): loop_gates.unseen_tries(pin_looks, cap, r)
                                 for r in range(1, loop_gates.MAX_REPEATS + 1)},
                       "lines": unseen_room_lines({"looks": pin_looks, "cap": cap, "repeats": spec.default_repeats,  # 5.2 DR
                                                   "noun": spec.item_noun_plural,  # 5.2 DF-A
                                                   "last_pin_looks": self._last_pin_looks(repo.id, summary.tree_hash)
                                                   if pin_looks == 0 else None})}
        return {"ok": True, "repo": repo.id, "unseen_room": unseen_room,
                "commits": [{"commit": c, "age_s": max(0, int(now - t)), "label": x["label"],
                             "same_as_approved": x["same_as_approved"]} for (c, t), x in zip(commits, labels)],
                "commit": commit, "last_pin": last,
                # S5 start-from: the approved version, and the start the chosen pin defaults to
                "approved": self._approved_view(approved),
                "start_default": self._default_start(approved, chosen),
                "files": [{"path": p, "size": s, "author_date": summary.author_date[:30]} for p, s in summary.files[:500]],
                "changed": list(summary.changed_since[:500]) if summary.changed_since is not None else None,
                # 5.2 SF2 (S-3 in the collector): the goal is free text, shown only at privacy off (plan §11)
                "loop": {"goal": spec.goal if privacy == "off" else None, "noun_plural": spec.item_noun_plural,
                         "runs_candidate_code": spec.runs_candidate_code,
                         "models": {"proposer": spec.proposer_model, "eval": spec.eval_model},
                         # RG: the split sizes (the paired gate's 5-item rule), the setup's per-run estimates and the
                         # headroom band, with the start version's check-item share once an earlier run measured it
                         "splits": {lr.SPLIT_WORDS[x]: spec.splits[x] for x in loops.SPLITS},
                         "direction": spec.direction},
                "defaults": {"iterations": int(spec.budgets["iterations"]), "best_of": spec.best_of,
                             "cost_cap_usd": float(spec.budgets["cost_cap_usd"]), "plateau": int(spec.budgets["plateau"]),
                             "repeats": spec.default_repeats},  # 5.2 DR: the loop's own default
                # RG follow-up (L7): K, the start version's check re-runs at setup, so the UI never hard-codes it
                "reruns": lr.K_RERUNS,
                "estimates": self._estimates(spec),
                # fix round M1: the headroom share per start choice, keyed on (grader hash, start rules)
                "headroom": headrooms[self._default_start(approved, chosen)],
                "headrooms": headrooms}

    @staticmethod
    def _estimates(spec: loops.LoopSpec) -> dict:
        """The run's fixed first estimates per run unit (what the cost cap starts from), in the UI's split words."""
        first = lr.default_first_estimates(spec)
        return {"propose": first["propose"], **{lr.SPLIT_WORDS[x]: first[f"eval:{x}"] for x in loops.SPLITS}}

    def _known_headroom(self, repo_id: str, pin_hash: str, tree_hash: str | None, spec: loops.LoopSpec) -> dict:
        """RG: the headroom band, and the share once known: the newest earlier run of this repo under this grader hash
        whose start version had these rules (fix round M1: (pin hash, start tree hash), so a start from the approved
        version and a start from the pin as is each get their own) and measured its K check re-runs. Never the unseen
        items."""
        share = state = None
        with self._mu:
            runs = sorted((r for r in self.runs.values() if r.meta.get("repo_id") == repo_id),
                          key=lambda r: r.meta.get("created_wall", 0.0), reverse=True)
        for run in runs:
            with run.lock:
                s = run.runner.s
                if tree_hash is None or run.meta.get("pin_hash") != pin_hash \
                        or s["run"]["start"]["tree_hash"] != tree_hash or s["noise"] is None:
                    continue
                found = loop_gates.headroom(s["noise"]["dev_means"], spec.headroom, spec.direction)
            if found is not None:
                share, state = found.share, found.state
            break
        return {"low": spec.headroom[0], "high": spec.headroom[1], "share": share, "state": state}

    def _pin_summary(self, repo: Path, commit: str, last: str | None) -> loops.PinSummary:
        with tempfile.TemporaryDirectory(prefix="mc-pin-", dir=self._scratch()) as work:
            try:
                return loops.pin_summary(self.loop_git, repo, commit, Path(work), previous=last)
            except loops.ExportError as exc:
                raise WiringError(409, "grader refused", L._ascii_line(str(exc), 200)) from None

    def _scratch(self) -> str:
        self.l.ensure_folder()
        top = self.l.folder / LOOPS_DIR
        top.mkdir(exist_ok=True)
        return str(top)

    # --- launch: prepare and commit (Windows Hello) ------------------------------------------------------------------------------
    def prepare(self, body) -> dict:
        if not isinstance(body, dict) or set(body) - LOOP_PREPARE_KEYS or not LOOP_PREPARE_REQUIRED <= set(body):
            raise WiringError(400, "invalid request", "The loop launch was not understood.")
        self._require_state()  # 5.2 DF-A
        privacy = _privacy(body)
        models = body["models"]
        if not isinstance(models, dict) or set(models) != {"proposer", "eval"}:
            raise WiringError(400, "invalid request", "models is {proposer, eval}.")
        if any(not isinstance(m, str) or m not in loops.LOOP_MODELS for m in models.values()):
            raise WiringError(400, "not an option", "A model is not one the loop may use.")
        for key, (lo, hi) in BOUNDS.items():
            if not _num_ok(body[key], lo, hi, float if key == "cost_cap_usd" else int):
                raise WiringError(400, "out of bounds", OUT_OF_RANGE)
        if "repeats" in body and not _num_ok(body["repeats"], 1, loop_gates.MAX_REPEATS, int):
            raise WiringError(400, "out of bounds", OUT_OF_RANGE)
        if not isinstance(body["pin"], str) or not L.COMMIT_RX.fullmatch(body["pin"]):
            raise WiringError(400, "invalid request", "The pin is not a commit.")
        start_choice = body.get("start")  # S5 start-from: missing is the default; anything else is one of the two
        if "start" in body and (not isinstance(start_choice, str) or start_choice not in START_CHOICES):
            raise WiringError(400, "invalid request", "start is approved or pin.")
        settings = self.l.settings()
        self.l._require_approved(settings)
        repo = self._repo(body["repo"])
        self._require_history(repo.id)  # 5.2 DF-A fix round (S2)
        self._check_room(repo.id)
        if self.python is None or not self.has_pytest(self.python):
            raise WiringError(503, "no pytest", NO_PYTEST)
        cli = self.l.cli()
        if cli is None:
            raise WiringError(503, "no cli", "The Claude CLI was not found.")
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        commits = [c for c, _t in self._commits(Path(repo.path))]
        if body["pin"] not in commits:
            raise WiringError(400, "not an option", "That commit is not one the pin may name.")
        spec, problem = self._spec_at(Path(repo.path), body["pin"])
        if spec is None:
            raise WiringError(409, "no loop", problem or "No loop.json at that commit.")
        repeats = body.get("repeats", spec.default_repeats)  # 5.2 DR: a request's own repeats win, else the loop's default
        raw_spec = self.l.git(Path(repo.path), ["show", "--no-textconv", "--end-of-options", f"{body['pin']}:loop.json"]).out
        template = self._template()
        if models["proposer"] not in template.models:
            raise WiringError(400, "not an option", "The proposer template does not allow that model.")
        last = self.pins.get(repo.id)
        path, pin = Path(repo.path), body["pin"]
        summary_pin = self._pin_summary(path, pin, last)
        # S5 start-from: the approved version's rules on the pin (a start commit), or the pin as is
        approved, labels = self._pin_options(repo, [pin], privacy)
        differs = labels[0]["same_as_approved"] is False
        choice = start_choice or self._default_start(approved, labels[0])
        if choice == "approved" and approved is None:
            raise WiringError(409, "no approved version", "This repository has no approved loop version to start from.")
        if choice == "approved" and not differs:
            choice = "pin"  # the pin already holds the approved rules: it starts as is (the same version)
        start_commit = pin
        with tempfile.TemporaryDirectory(prefix="mc-start-", dir=self._scratch()) as work:
            if choice == "approved":
                try:
                    with loops.export_harness(self.loop_git, path, approved["commit"], Path(work)):
                        pass
                except loops.ExportError as exc:
                    raise WiringError(409, "harness refused", L._ascii_line(
                        f"The approved version's rules could not be exported: {exc} Nothing was started.", 200)) from None
                start_commit = self._make_start(path, pin, approved)
                try:  # immutable/ and loop.json are the pin's, so the grader hash must be the pin's: checked, not assumed
                    same_grader = loops.grader_hash_at(self.loop_git, path, start_commit, Path(work)) \
                        == summary_pin.tree_hash
                except loops.ExportError:
                    same_grader = False
                if not same_grader:
                    raise WiringError(409, "grader refused", "The start commit's grader would differ from the pin's. "
                                                             "Nothing was started.")
            try:
                with loops.export_harness(self.loop_git, path, start_commit, Path(work)) as exported:
                    start_tree = exported.tree_hash
            except loops.ExportError as exc:
                raise WiringError(409, "harness refused", L._ascii_line(str(exc), 200)) from None
        with self._mu:
            known = [dict(v) for v in self.versions.get(repo.id, [])]
        floor = self._number_floor(repo.id)
        # the start number: a known version with the same harness tree hash (v3 stays v3, whichever commit holds it);
        # 5.2 D1: else a lineage entry with that tree, else the lineage's next number (one number names one version)
        same = [v["number"] for v in known if v["tree_hash"] == start_tree] or self._lineage_numbers_of(repo.id, start_tree)
        number = min(same) if same else max([v["number"] for v in known] + [0, (floor or 1) - 1]) + 1
        start = {"number": number, "commit": start_commit, "tree_hash": start_tree}
        driver_sha = self._driver_sha(path, start_commit)  # 5.2 D1: the loop-version id's driver.md part
        others = [{"number": v["number"], "tree_hash": v["tree_hash"]} for v in known if v["number"] != number]
        run_id = str(uuid.uuid4())
        with self._mu:
            looks = dict(self.looks.get(f"{repo.id}:{summary_pin.tree_hash}") or {s: 0 for s in loops.SPLITS})
        cap = loop_gates.unseen_cap(spec.splits["holdout"], spec.look_limits)
        # 5.2 FX1: before Hello, nothing started; room for the setup's scoring and one try's (review 2: a run that could
        # only score its start version would pay for a setup and stop with no card), counting runs not yet folded in
        # (review 5: a stopped run before its end)
        pin_looks = max(int(looks.get("holdout", 0)), self._holdout_looks(repo.id, summary_pin.tree_hash))
        # 5.2 BR: the start version's unseen scores stored under exactly this key (pin, dataset version, its tree, R and
        # the eval model): its setup then takes no unseen look, so the launch needs room for one try's R only
        found = self._reusable(repo.id, summary_pin.tree_hash, start_tree, repeats, spec, models["eval"])
        reuse = self._reuse_record(repo.id, found[1]) if found is not None else None
        _unseen_room_or_refuse(pin_looks, loop_gates.launch_looks(repeats, reuse is not None), cap,
                               REUSE_WHAT if reuse is not None else LAUNCH_WHAT, spec.item_noun_plural)
        # FX1 fix round (E3, S1): the room in tries, and a re-pin that starts the count again, said before Hello
        room = {"looks": pin_looks, "cap": cap, "repeats": repeats, "reused": reuse is not None,
                "last_pin_looks": self._last_pin_looks(repo.id, summary_pin.tree_hash) if pin_looks == 0 else None,
                "noun": spec.item_noun_plural,  # 5.2 DF-A: the agreed room line names the loop's own items
                "also_registered": self._also_registered(repo, settings)}  # 5.2 DF-A (security 2b)
        try:  # the runner's own range checks, now (a value it would refuse never reaches Hello)
            lr.make_run_spec(run_id=run_id, loop_json=raw_spec.decode("utf-8"), pin_hash=summary_pin.tree_hash,
                             start=start, started_at=self._now(), iterations=body["iterations"],
                             best_of=body["best_of"], cost_cap_usd=float(body["cost_cap_usd"]),
                             plateau=body["plateau"], loop_wall_s=settings.loop_wall_s,
                             known_versions=others, prior_looks=looks, repeats=repeats, number_floor=floor,
                             reuse=reuse)
        except (lr.RunnerError, UnicodeDecodeError):  # 5.2 DF-A (nit 14): the runner's own text is for developers
            raise WiringError(400, "out of bounds", OUT_OF_RANGE) from None
        if choice == "approved":
            n = approved["version"]
            rules = f"approved version {n}" if n is not None else "the approved version"
            start_line = f"Start from: {rules} (its rules on grader pin {pin[:7]})"
        else:
            words = self._rules_of(repo, start_tree, approved)[1]  # the export's own hash: the number's mapping
            start_line = f"Start from: the pinned commit as is (rules: {words})"
        launch_id = str(uuid.uuid4())
        summary = launch_summary(spec=spec, run_id=run_id, repo=repo, privacy=privacy, start=start,
                                 body={**body, "repeats": repeats}, loop_wall_s=settings.loop_wall_s, pin=summary_pin,
                                 last_pin=last, template=template, models=models, start_line=start_line,
                                 pin_label=labels[0]["label"], unseen_room=room,
                                 reuse_from=None if reuse is None else _run_words(reuse["run"]))
        values = {"run_id": run_id, "repo_id": repo.id, "repo_path": repo.path, "repo_name": repo.name,
                  "pin": body["pin"], "pin_hash": summary_pin.tree_hash, "loop_json": raw_spec.decode("utf-8"),
                  "start": start, "iterations": body["iterations"], "best_of": body["best_of"],
                  "cost_cap_usd": float(body["cost_cap_usd"]), "plateau": body["plateau"], "repeats": repeats,
                  "models": dict(models), "template_version": template.version, "loop_sha": spec.sha256,
                  "known": others, "looks": looks, "unseen_cap": cap,
                  # 5.2 BR: the stored entry the summary promised to reuse (its key id and seal), else None
                  "reuse_key": found[0] if found is not None else None,
                  "reuse_seal": found[1]["seal"] if found is not None else None,
                  "start_ref": START_REF.format(run_id=run_id) if start_commit != pin else None,
                  "loop_wall_s": settings.loop_wall_s, "driver_sha256": driver_sha, "number_floor": floor,
                  "active_tip": self._active_tip(path),  # 5.2 D8: the approved version the summary was made against
                  "record_active": self._record_active(repo.id)[1]}  # 5.2 D3: and the record's (start-from reads it)
        with self._mu:  # 5.2 FX1 (S-L2, E-L2): purge, cap check, nonce and insert under one hold (hello_gate.prepare)
            self._purge()
            if len(self._pending) >= L.MAX_PENDING:
                raise WiringError(503, "too many pending", "Too many loop launches are waiting for Hello.")
            nonce = self.l.presence.issue(L.PURPOSE, launch_id)
            if not isinstance(nonce, str) or not L.NONCE_RX.fullmatch(nonce):
                raise WiringError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
            self._pending[launch_id] = PendingLaunch(launch_id, nonce, summary, self.l.mono(), values)
        return {"ok": True, "launch_id": launch_id, "nonce": nonce, "summary": summary, "purpose": L.PURPOSE,
                "expires_in_s": L.PREPARE_TTL_S, "may_run_commands": spec.runs_candidate_code, "presence": True}

    def _check_no_recorded_shadow(self, repo_id: str) -> None:
        """(never under _mu: it takes the lineage lock) Fix round 3: a shadow the record still holds (none in memory: its
        end at a restart not yet written) blocks a new run as one in memory does."""
        if self._recorded_shadow(repo_id) is not None:
            raise WiringError(409, "shadow running", SHADOW_NO_RUN)
        if self._recorded_ab(repo_id) is not None:  # 5.2 D5: an A/B only in the record, likewise
            raise WiringError(409, "ab running", AB_NO_RUN)

    def _check_room(self, repo_id: str, recorded: bool = True) -> None:
        running = self.running()
        if any(r.meta["repo_id"] == repo_id for r in running):
            raise WiringError(409, "loop running", "A loop is already running on this repository.")
        if self._shadow_on(repo_id):  # 5.2 D3: one shadow per repo, and no new run beside it
            raise WiringError(409, "shadow running", SHADOW_NO_RUN)
        if self._ab_on(repo_id):  # 5.2 D5: no new run beside an A/B
            raise WiringError(409, "ab running", AB_NO_RUN)
        if recorded:
            self._check_no_recorded_shadow(repo_id)
        if len(running) >= MAX_LOOPS:
            raise WiringError(409, "too many loops", f"{MAX_LOOPS} loops are running: stop one first.")

    def _purge(self) -> None:
        now = self.l.mono()
        for key in [k for k, p in self._pending.items() if now - p.created_mono > L.PREPARE_TTL_S]:
            del self._pending[key]
        for key in [k for k, p in self._cards.items() if now - p.created_mono > L.PREPARE_TTL_S]:
            del self._cards[key]
        for key in [k for k, p in self._promotions.items() if now - p.created_mono > L.PREPARE_TTL_S]:
            del self._promotions[key]
        for key in [k for k, p in self._ab_pending.items() if now - p.created_mono > L.PREPARE_TTL_S]:
            del self._ab_pending[key]

    def _proved(self, purpose: str, bind: str, item_id: str, nonce: str, signature_b64: str, summary: str,
                created: float) -> None:
        """The Hello proof for one prepared item under ITS purpose (5.2 D3: the launch's, a card's or a promotion's; the
        nonce was issued for that purpose and bind only, so a signature made for another purpose never verifies)."""
        if self.l.mono() - created > L.PREPARE_TTL_S:
            self.l.presence.prove(purpose, bind, nonce, None, b"")
            raise WiringError(409, "expired", "That expired: prepare it again.")
        refused = WiringError(403, "proof refused", "The Windows Hello proof was not accepted.")
        try:
            signature = base64.b64decode(signature_b64, validate=True)
        except (binascii.Error, ValueError):
            signature = None
        if signature is not None and not 0 < len(signature) <= L.MAX_SIGNATURE_BYTES:
            signature = None
        if not self.l.presence.prove(purpose, bind, nonce, signature, L.proof_message(item_id, nonce, summary)):
            raise refused

    def commit(self, body) -> dict:
        if not isinstance(body, dict) or set(body) != {"launch_id", "nonce", "signature"} \
                or not isinstance(body["launch_id"], str) or not L.UUID_RX.fullmatch(body["launch_id"]) \
                or not isinstance(body["nonce"], str) or not L.NONCE_RX.fullmatch(body["nonce"]) \
                or not isinstance(body["signature"], str) or len(body["signature"]) > 2 * L.MAX_SIGNATURE_BYTES:
            raise WiringError(400, "invalid request", "The commit was not understood.")
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        with self._mu:
            pending = self._pending.pop(body["launch_id"], None)  # single use, whatever happens next
        if pending is None:
            raise WiringError(409, "unknown launch", "That loop launch was not prepared, or was already used.")
        if not hmac.compare_digest(body["nonce"], pending.nonce):
            self.l.presence.prove(L.PURPOSE, pending.launch_id, body["nonce"], None, b"")
            raise WiringError(403, "proof refused", "The Windows Hello proof was not accepted.")
        self._proved(L.PURPOSE, pending.launch_id, pending.launch_id, body["nonce"], body["signature"], pending.summary,
                     pending.created_mono)
        v = pending.values
        settings = self.l.settings()
        self.l._require_approved(settings)
        repo = settings.repo(v["repo_id"])
        if repo is None or L._norm_path(repo.path) != L._norm_path(v["repo_path"]):
            raise WiringError(409, "settings changed", "The launch repository changed since the summary was shown.")
        floor = self._number_floor(v["repo_id"])  # 5.2 D1 (before the runs lock: the lineage lock is never taken in it)
        if floor != v.get("number_floor"):  # D1 review 7: versions were numbered since the summary (its start number
            # may now name another version): the user prepares again, nothing was started
            raise WiringError(409, "settings changed", "New loop versions were recorded since the summary was shown. "
                                                       "Prepare the launch again.")
        reuse = self._reuse_at_commit(v)  # 5.2 BR (before the runs lock: it reads the lineage record)
        self._require_state()  # 5.2 DF-A: never on a state file that could not be read
        self._require_history(v["repo_id"])  # 5.2 DF-A fix round (S2)
        record = self._record_looks(v["repo_id"], v["pin_hash"])  # 5.2 DF-A: the record's floor (takes the lineage lock)
        # 5.2 D8 (the stale race): under the repo's lock, so a card's decision on this repo (card_commit holds it from
        # its stale check to its ref move) is either all before this run exists (and a moved mc-loop/active refuses this
        # launch) or all after it (that card is then refused: stale)
        with self._repo_lock(v["repo_id"]), self._record_unmoved(v["repo_id"], v.get("record_active")), self._mu:
            self._check_room(v["repo_id"], recorded=False)  # (checked by _record_unmoved, before _mu)
            expect = self._active_tip(Path(v["repo_path"]))
            if v.get("active_tip") is not None and expect != v["active_tip"]:
                # 5.2 D8 (the stale race): an approval moved mc-loop/active since the summary, whose start (and its
                # "approved version" rules) were chosen before it: the user prepares again, nothing was started
                raise WiringError(409, "settings changed", ACTIVE_CHANGED)
            # 5.2 FX1: the looks NOW (an A/B may have scored since the summary), never fewer than the summary's, so the
            # run's cap counts every look; and checked again, nothing started past it
            now_looks = self.looks.get(f"{v['repo_id']}:{v['pin_hash']}") or {}
            prior = {s: max(int(v["looks"].get(s, 0)), int(now_looks.get(s, 0))) for s in loops.SPLITS}
            prior["holdout"] = max(prior["holdout"], self._holdout_looks(v["repo_id"], v["pin_hash"],  # (review 5)
                                                                         record=record))  # (DF-A: read before _mu)
            _unseen_room_or_refuse(prior["holdout"], loop_gates.launch_looks(v["repeats"], reuse is not None),
                                   v["unseen_cap"], REUSE_WHAT if reuse is not None else LAUNCH_WHAT)
            spec = lr.make_run_spec(run_id=v["run_id"], loop_json=v["loop_json"], pin_hash=v["pin_hash"],
                                    start=v["start"], started_at=self._now(), iterations=v["iterations"],
                                    best_of=v["best_of"], cost_cap_usd=v["cost_cap_usd"], plateau=v["plateau"],
                                    loop_wall_s=v["loop_wall_s"], known_versions=v["known"], prior_looks=prior,
                                    repeats=v["repeats"], number_floor=floor, reuse=reuse)
            if v["start_ref"] is not None:  # S5 start-from: the run-scoped ref, created (never moved) after Hello
                made = self.loop_git(Path(v["repo_path"]), [*loops.GIT_GLOBAL, *NO_HOOKS, "update-ref", "-m",
                                                            "Mission Control: loop start", v["start_ref"],
                                                            v["start"]["commit"], ZERO_OID])
                if getattr(made, "code", 1) != 0:
                    raise WiringError(409, "start refused", NO_START)
            meta = {"run_id": v["run_id"], "repo_id": v["repo_id"], "repo_path": v["repo_path"],
                    "repo_name": v["repo_name"], "pin": v["pin"], "pin_hash": v["pin_hash"], "models": v["models"],
                    "template_version": v["template_version"], "loop_sha": v["loop_sha"],
                    "created_wall": self._now(), "ref_mirror": "unknown",
                    "mirror_expect": expect if L.COMMIT_RX.fullmatch(expect) else ZERO_OID, "diffs": {}, "notes": {},
                    "seq": 0, "run_ended": False, "alert": False}
            # 5.2 D1: the loop-version id at the run's start (the pin hash and loop.json's sha stay beside it)
            meta["driver_sha256"] = v.get("driver_sha256")
            meta["loop_version_id"] = lineage.loop_version_id(lineage.lv_fields(meta, spec, v.get("driver_sha256")))
            if v["start_ref"] is not None:
                meta.update(start_ref=v["start_ref"], start_commit=v["start"]["commit"])
            run = LoopRun(meta, lr.LoopRunner.new(spec))
            run.mono_mark = float(self.l.mono())  # 5.2 D8 (E-7): its time counts from its start
            self._start_seq += 1  # 5.2 D8: the newest start on its repo (until _mark_stale has marked older cards)
            run.start_seq = self._start_seq
            self.runs[run.run_id] = run
            self.pins[v["repo_id"]] = v["pin"]
            known = self.versions.setdefault(v["repo_id"], [])
            if not any(x["commit"] == v["start"]["commit"] or x["number"] == v["start"]["number"] for x in known):
                known.append(dict(v["start"]))  # a matched number (same rules) is already known: one entry per number
        ts = L.now_ts(self.l.wall())
        spec_obj = run.runner.spec
        self.l._emit_built(lambda: [
            self._loop_event("run.started", run, f"loop:{run.run_id}:run.started",
                             {"script_name": f"loop {spec_obj.name}"[:40],
                              "project_label": self._project_label(run)}, ts),
            self._loop_event("run.status", run, f"loop:{run.run_id}:working", {"status": "working"}, ts)])
        self._save(run)
        self._mark_stale(run)  # E-3: older runs' waiting cards on this repository (their own decide checks it too)
        return {"ok": True, "launch_id": pending.launch_id, "run_id": run.run_id, "status": "starting"}

    # --- promotion cards (Windows Hello) -------------------------------------------------------------------------------------------
    def _stale_reason(self, run: LoopRun, card: Mapping) -> str | None:
        """C9 fix round E-3 (the run's lock held): why the waiting `card` may no longer be decided, else None.
        - a newer run on the same repository started after it was made (marked at that run's commit);
        - another run on the repository is live (it builds on its own start, not on this card's);
        - refs/heads/mc-loop/active is no longer where this run last left it: the card's `against` version's commit once
          this run approved a version, the ref read at launch before that (mirror_expect). A ref that git could not
          read refuses too (fail closed).
        A stopped run's card with none of these is still decided as before."""
        if card["id"] in (run.meta.get("stale_cards") or ()):
            return STALE_NEWER_RUN
        repo_id = run.meta["repo_id"]
        if any(r is not run and r.meta.get("repo_id") == repo_id for r in self.running()):
            return STALE_RUNNING
        with self._mu:  # 5.2 D8: a newer run started here before _mark_stale reached this run (even if since stopped)
            newer = any(r is not run and r.meta.get("repo_id") == repo_id and r.start_seq > run.start_seq
                        for r in self.runs.values())
        if newer:
            return STALE_NEWER_RUN
        tip = self.loop_git(Path(run.meta["repo_path"]), [*loops.GIT_GLOBAL, *NO_HOOKS, "rev-parse", "--verify",
                                                          "--quiet", "--end-of-options", ACTIVE_REF])
        code, out = getattr(tip, "code", None), (getattr(tip, "out", b"") or b"").decode("ascii", "replace").strip()
        if getattr(tip, "refusal", None) or getattr(tip, "complete", True) is not True:
            return STALE_UNCHECKED
        if code == 0 and L.COMMIT_RX.fullmatch(out):
            now = out
        elif code == 1 and not out:  # --verify --quiet: no such ref
            now = ZERO_OID
        else:
            return STALE_UNCHECKED
        return None if now == (run.meta.get("mirror_expect") or ZERO_OID) else STALE_MOVED

    def _mark_stale(self, new_run: LoopRun) -> None:
        """C9 fix round E-3: a new run started on a repository: every other run's waiting card there is stale for good
        (recorded in its meta, so a restart keeps it), and its card event closes ("superseded", so it leaves Needs you)."""
        with self._mu:
            older = [r for r in self.runs.values() if r is not new_run and r.meta.get("repo_id") == new_run.meta["repo_id"]]
        for run in older:
            with run.lock:
                card = run.runner.pending_card()
                if card is None or card["id"] in (run.meta.get("stale_cards") or ()):
                    continue
                run.meta["stale_cards"] = [*(run.meta.get("stale_cards") or ()), card["id"]][-100:]
                self._card_event(run, card["id"], card["version"], "superseded")
                self._save(run)

    def card_prepare(self, body) -> dict:
        if not isinstance(body, dict) or set(body) - CARD_PREPARE_KEYS or not {"run_id", "card_id", "decision"} <= set(body):
            raise WiringError(400, "invalid request", "The decision was not understood.")
        privacy = _privacy(body)
        if body["decision"] not in DECISIONS:
            raise WiringError(400, "invalid request", "The decision is approve or turn_down.")
        run = self._get(body["run_id"])
        if not isinstance(body["card_id"], str) or not schema_bind_ok(body["card_id"]):
            raise WiringError(400, "invalid request", "That is not a card id.")
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        with run.lock:
            card = run.runner.pending_card()
            if card is None or card["id"] != body["card_id"]:
                raise WiringError(409, "not pending", NOT_PENDING)
            stale = self._stale_reason(run, card)
            if stale is not None:
                raise WiringError(409, "stale", stale)
            version = run.runner._version(card["version"])
            target = lineage.version_id(version["commit"], version["tree_hash"])
            active_commit = self._record_active(run.meta["repo_id"])[1]
            summary = card_summary(run, card, body["decision"] == "approve", privacy, target, active_commit)
        if not summary_bound(summary, target, active_commit):  # 5.2 D3: a summary without its fixed lines is refused
            raise WiringError(500, "summary refused", "The decision's summary was not built right. Nothing was changed.")
        prepare_id = str(uuid.uuid4())
        with self._mu:  # 5.2 FX1 (S-L2, E-L2): the purge, the cap check, the nonce and the insert under one hold, as
            # hello_gate.prepare (AS review #7): concurrent prepares can never push the waiting count past the cap
            self._purge()
            # a retry for the same card replaces its own slot (the presence pool evicts the oldest for the same bind)
            for key in [k for k, p in self._cards.items() if p.card_id == card["id"]]:
                del self._cards[key]
            if len(self._cards) >= L.MAX_PENDING:
                raise WiringError(503, "too many pending", "Too many decisions are waiting for Hello.")
            nonce = self.l.presence.issue(CARD_PURPOSE, card["id"])  # 5.2 D3: bound to the card, under its purpose
            if not isinstance(nonce, str) or not L.NONCE_RX.fullmatch(nonce):
                raise WiringError(503, "too many pending", "Too many decisions are waiting for Hello. Try again later.")
            self._cards[prepare_id] = PendingCard(prepare_id, nonce, summary, self.l.mono(), run.run_id, card["id"],
                                                  body["decision"] == "approve", target, active_commit)
        return {"ok": True, "prepare_id": prepare_id, "nonce": nonce, "summary": summary, "purpose": CARD_PURPOSE,
                "expires_in_s": L.PREPARE_TTL_S, "presence": True}

    def card_commit(self, body) -> dict:
        if not isinstance(body, dict) or set(body) != {"prepare_id", "nonce", "signature"} \
                or not isinstance(body["prepare_id"], str) or not L.UUID_RX.fullmatch(body["prepare_id"]) \
                or not isinstance(body["nonce"], str) or not L.NONCE_RX.fullmatch(body["nonce"]) \
                or not isinstance(body["signature"], str) or len(body["signature"]) > 2 * L.MAX_SIGNATURE_BYTES:
            raise WiringError(400, "invalid request", "The decision was not understood.")
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        with self._mu:
            pending = self._cards.pop(body["prepare_id"], None)
        if pending is None:
            raise WiringError(409, "unknown decision", "That decision was not prepared, or was already used.")
        if not hmac.compare_digest(body["nonce"], pending.nonce):
            self.l.presence.prove(CARD_PURPOSE, pending.card_id, body["nonce"], None, b"")
            raise WiringError(403, "proof refused", "The Windows Hello proof was not accepted.")
        self._proved(CARD_PURPOSE, pending.card_id, pending.prepare_id, body["nonce"], body["signature"],
                     pending.summary, pending.created_mono)
        if not summary_bound(pending.summary, pending.target, pending.active_commit):
            raise WiringError(500, "summary refused", "The decision's summary was not built right. Nothing was changed.")
        run = self._get(pending.run_id)
        # 5.2 D8 (the stale race, fixed): the repo's lock from the stale check to the decision's ref move, so a new run on
        # the repo (commit takes the same lock) can't start in between; it starts before (this card is refused: stale) or
        # after (if this approval moved mc-loop/active, its launch is refused: prepared against the old approved version)
        with run.lock, self._repo_lock(run.meta["repo_id"]):
            card = run.runner.pending_card()
            if card is None or card["id"] != pending.card_id:  # superseded or closed since the summary was shown
                raise WiringError(409, "not pending", NOT_PENDING)
            if self._record_active(run.meta["repo_id"])[1] != pending.active_commit:  # 5.2 D3: a go-live or revert
                raise WiringError(409, "stale", ACTIVE_MOVED)  # (first: the record is the truth, the ref its mirror)
            stale = self._stale_reason(run, card)  # E-3: again, after the Hello (a run may have started meanwhile)
            if stale is not None:
                raise WiringError(409, "stale", stale)
            commands = run.runner.handle(lr.Decision(pending.card_id, pending.approved), self._now(), self._slots)
            run.snapshot()
            # fix round L-f: harness.accepted is emitted before the ref moves (the brief's order: state, event, mirror)
            accepted = [c for c in commands if isinstance(c, lr.EmitEvent) and c.type == "harness.accepted"]
            commands = [c for c in commands if c not in accepted]
            at = next((i for i, c in enumerate(commands) if isinstance(c, lr.SetActive)), len(commands))
            commands[at:at] = accepted
            if run.restarted:
                self._run_commands(run, commands)
            else:  # only the decision's own effects while a restart is pending (no starts)
                self._run_no_starts(run, commands)
            self._after(run)
            self._save(run)
            active = run.runner.s["active"]
        # 5.2 D3: an approval moves no ref; the mirror says how the ref stands against the record (M1)
        mirror = self._ref_state(run.meta["repo_path"], self._record_active(run.meta["repo_id"])[1])
        return {"ok": True, "run_id": run.run_id, "card_id": pending.card_id,
                "decision": "approve" if pending.approved else "turn_down", "active_version": active,
                "ref_mirror": mirror}

    def _run_no_starts(self, run: LoopRun, commands: list) -> None:
        """Commands without starting anything (a stop; a decision while a restart is pending): every end a command
        returns goes back to the runner, and what the runner then asks is run the same way (review L3, contract 2)."""
        queue = list(commands)
        for _ in range(10_000):
            if not queue:
                return
            command = queue.pop(0)
            if isinstance(command, (lr.StartChild, lr.RunPreGates)):
                continue
            for event in self._command(run, command):
                queue.extend(run.runner.handle(event, self._now(), self._slots))
                run.snapshot()

    # --- stop (no Hello) -------------------------------------------------------------------------------------------------------
    def stop(self, body) -> dict:
        if not isinstance(body, dict) or set(body) != {"run_id"}:
            raise WiringError(400, "invalid request", "The stop was not understood.")
        run = self._get(body["run_id"])
        with run.lock:
            if run.stopped():
                raise WiringError(409, "not running", "That loop is not running.")
            commands = run.runner.handle(lr.StopRequested(), self._now(), self._slots)
            run.snapshot()
            self._run_no_starts(run, commands)  # a stop only kills and reports: nothing new starts
            self._after(run)
            self._save(run)
            return {"ok": True, "run_id": run.run_id, "status": "stopped"}


    # --- 5.2 D3: promotion (go-live, revert, shadow), each move with its own Hello purpose (plan §6) ---------------------
    def _record_active(self, repo_id) -> tuple["lineage.Store | None", str, str | None]:
        """(the repo's store, the record's active commit, the active id). The commit is NO_ACTIVE when the record holds
        no active version and UNKNOWN_ACTIVE when the record can't be read. Never the mc-loop/active ref (M1). Takes the
        lineage lock: never called while _mu is held."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id) if lineage.file_stem(repo_id) else None
            if store is None:
                return None, UNKNOWN_ACTIVE, None
            entry = store.entries.get(store.active) if store.active is not None else None
            if entry is None:
                return store, NO_ACTIVE, None
            return store, entry["commit"], entry["id"]

    @contextlib.contextmanager
    def _record_unmoved(self, repo_id: str, expected: str | None):
        """(entered under the repo's lock, before _mu) A launch prepared against one active version is refused once a
        go-live or revert moved it (its start-from was chosen from the record)."""
        if expected is not None and self._record_active(repo_id)[1] != expected:
            raise WiringError(409, "settings changed", ACTIVE_CHANGED)
        self._check_no_recorded_shadow(repo_id)  # (fix round 3: here, before _mu, for _check_room under it)
        yield

    def _repo_live(self, repo_id: str) -> bool:
        """A loop run on the repo is live (not stopped) or still owes a child's end: no promotion move meanwhile."""
        with self._mu:
            runs = [r for r in self.runs.values() if r.meta.get("repo_id") == repo_id]
        return any(not r.stopped() or r.busy() for r in runs)

    def _shadow_on(self, repo_id: str) -> bool:
        with self._mu:
            return repo_id in self._shadows

    def _ref_state(self, repo_path: str, active_commit: str) -> str:
        """The mc-loop/active ref against the record: "ok" (it names the record's active commit, or neither exists),
        "differs" (an agent or a hand moved it: it is never offered as a revert or the default start) or "unknown"."""
        if active_commit == UNKNOWN_ACTIVE:
            return "unknown"
        try:
            tip = self.loop_git(Path(repo_path), [*loops.GIT_GLOBAL, *NO_HOOKS, "rev-parse", "--verify", "--quiet",
                                                  "--end-of-options", ACTIVE_REF])
        except Exception:  # noqa: BLE001 - git could not say
            return "unknown"
        code, out = getattr(tip, "code", None), (getattr(tip, "out", b"") or b"").decode("ascii", "replace").strip()
        if getattr(tip, "refusal", None) or getattr(tip, "complete", True) is not True:
            return "unknown"
        if code == 0 and L.COMMIT_RX.fullmatch(out):
            now = out
        elif code == 1 and not out:
            now = NO_ACTIVE
        else:
            return "unknown"
        return "ok" if now == active_commit else "differs"

    @staticmethod
    def _number_of(entry: Mapping | None) -> int | None:
        numbers = sorted(a["number"] for a in entry["appearances"]) if entry is not None else []
        return numbers[0] if numbers else None

    def _pin_hash_of(self, repo_id: str, pin: str) -> str | None:
        with self._mu:
            runs = sorted((r for r in self.runs.values() if r.meta.get("repo_id") == repo_id and r.meta.get("pin") == pin),
                          key=lambda r: float(r.meta.get("created_wall") or 0.0), reverse=True)
        return runs[0].meta["pin_hash"] if runs else None

    def _shadow_plan(self, repo_id: str, repo_path: str, store: "lineage.Store", entry: Mapping) -> tuple:
        """(the plan or None, a fixed reason label, the card's sentence): whether `entry` can be shadowed against the
        record's active version now, sized from the noise known before it starts (plan §6): the margin, the fresh items
        it needs, the next unused batch under the repo's last pin, the cost cap. Fewer fresh items than needed is said
        here, before anything is spent."""
        with self._lineage_mu:  # (the store's lines are read; _mu may be taken inside, never the other way round)
            return self._shadow_plan_locked(repo_id, repo_path, store, entry)

    def _spec_of(self, repo_id: str, repo_path: str):
        """The loop spec at the repo's last pin (cached per pin: a commit's loop.json never changes), or None."""
        pin = self.pins.get(repo_id)
        if pin is None:
            return None
        key = (repo_id, pin)
        if key not in self._specs:
            spec = self._spec_at(Path(repo_path), pin)[0]
            if spec is None:
                return None
            if len(self._specs) > 64:
                self._specs.clear()
            self._specs[key] = spec
        return self._specs[key]

    def _shadow_plan_locked(self, repo_id: str, repo_path: str, store: "lineage.Store", entry: Mapping) -> tuple:
        pin = self.pins.get(repo_id)
        spec = self._spec_of(repo_id, repo_path)
        pin_hash = self._pin_hash_of(repo_id, pin) if pin is not None else None
        if spec is None or pin_hash is None:
            return None, "no_pin", "This loop's grader pin could not be read, so a shadow test isn't possible now. " \
                                   "You can still make the version live with Go live."
        noun = spec.item_noun_plural
        if spec.shadow is None:
            return None, "no_fresh_items", NO_FRESH
        if store.active is None or store.active not in store.entries:
            return None, "no_active", "No active version to compare with, so a shadow test isn't possible yet. You can " \
                                      "still make the version live with Go live."
        gates = [a["gates"] for a in entry["appearances"] if isinstance(a.get("gates"), list)]
        noise = next((n for n in (loop_gates.shadow_noise(g, spec.splits["dev"]) for g in reversed(gates))
                      if n is not None), None)
        if noise is None:
            return None, "no_noise", "This version has no unseen score with its noise, so a shadow test can't be " \
                                     "sized. You can still make it live with Go live."
        margin = spec.shadow_margin if spec.shadow_margin is not None else loop_gates.SHADOW_MARGIN  # 5.2 D3q
        needed = loop_gates.shadow_items_needed(noise, margin)
        items, batches = spec.shadow
        if items < needed:  # (D3q self-review 4: a batch too small is said first; no wait for days would help it)
            return None, "not_enough_fresh_items", (f"Not enough fresh items: {items} new {noun}, the test needs "
                                                    f"{needed}. You can still make it live with Go live.")
        fresh = self._shadow_fresh(Path(repo_path), pin)  # 5.2 D3q (M1): (the days' tree id, their count) or None
        if fresh == UNREAD:  # (self-review 5: git could not answer now; not cached, asked again at the next view)
            return None, "no_pin", "This loop's grader pin could not be read, so a shadow test isn't possible now. " \
                                   "You can still make the version live with Go live."
        if fresh is None:
            return None, "not_enough_fresh_days", NOT_ENOUGH_FRESH.format(noun=noun)
        tree, days = fresh
        used = lineage.shadow_batches(store, pin_hash, tree,  # 5.2 D3q (L3): keyed on the days, not the pin
                                      lambda key: self._shadow_tree_of_hash(repo_id, Path(repo_path), key))
        batch = max(used) + 1 if used else 1
        if batch > batches:
            return None, "fresh_items_used", (f"Not enough fresh items: every fresh batch of {noun} in the frozen "
                                              f"grader was used. You can still make it live with Go live.")
        if days < items * batch:  # 5.2 D3q (M1): the grader would refuse the batch: said here, nothing used or spent
            return None, "not_enough_fresh_days", NOT_ENOUGH_FRESH.format(noun=noun)
        cap =loop_gates.SHADOW_COST_CAP_USD
        estimate = 2 * items * lr.EVAL_ITEM_USD.get(spec.eval_model, max(lr.EVAL_ITEM_USD.values()))
        if estimate > cap:
            return None, "over_cap", (f"A shadow test on {items} new {noun} would cost about {_money(estimate)}, over "
                                      f"its {_money(cap)} cap. You can still make it live with Go live.")
        plan = {"pin": pin, "pin_hash": pin_hash, "tree": tree, "days": days, "batch": batch, "items": items,
                "needed": needed, "margin": margin,
                "cost_cap": cap, "estimate": round(estimate, 6), "direction": spec.direction, "primary": spec.primary,
                "noun": noun, "noise": [noise.sigma_item, noise.sigma_run, noise.dev_items]}
        return plan, "ok", None

    def _shadow_fresh(self, repo: Path, pin: str):
        """5.2 D3q (M1, L3): (the git tree id of immutable/shadow/ at `pin`, the fresh day count its manifest declares),
        read with the no-hooks cat-file batch (counts only: the folder's id with --batch-check, so no day file name is
        read, and the manifest's bytes); None when the pin has no shadow folder or no well-formed manifest; UNREAD when
        git could not answer now. A pin's objects never change, so an answer is cached; a failed git call is not."""
        read = self._shadow_read(repo, pin)
        if read == UNREAD:
            return UNREAD
        tree, days = read
        return None if tree is None or days is None else (tree, days)

    def _shadow_read(self, repo: Path, pin: str):
        """(the shadow tree id or None, the manifest's day count or None) at `pin`, cached per pin; UNREAD when git
        could not answer (not cached). See _shadow_fresh."""
        if not isinstance(pin, str) or not L.COMMIT_RX.fullmatch(pin):
            return None, None
        cache = self._cache(self._fresh, repo, 1)
        if pin in cache:
            return cache[pin]
        got = self._batch(repo, [f"{pin}:{loops.SHADOW_FOLDER}"], contents=False)
        if got is None or len(got) != 1:
            return UNREAD
        folder = got[0]
        tree = folder[0] if folder is not None and folder[1] == "tree" and L.COMMIT_RX.fullmatch(folder[0]) else None
        days = None
        if tree is not None:
            blob = self._batch(repo, [f"{pin}:{loops.SHADOW_MANIFEST}"], contents=True)
            if blob is None or len(blob) != 1:
                return UNREAD
            manifest = blob[0]
            days = loops.shadow_manifest_days(manifest[2]) if manifest is not None and manifest[1] == "blob" else None
        cache[pin] = (tree, days)
        return tree, days

    def _shadow_tree_of_hash(self, repo_id: str, repo: Path, pin_hash: str) -> str | None:
        """5.2 D3q (L3): the shadow tree id under an older grader pin hash (a shadow line from before D3q names only its
        pin_hash): read at a pin a held run on this repo had with that hash (one grader hash, one immutable/ tree, so
        any such pin gives the same days); None when no held run had it or its pin has no shadow folder."""
        with self._mu:
            pins = [r.meta.get("pin") for r in self.runs.values()
                    if r.meta.get("repo_id") == repo_id and r.meta.get("pin_hash") == pin_hash]
        for pin in dict.fromkeys(p for p in pins if isinstance(p, str)):
            read = self._shadow_read(repo, pin)
            tree = read[0] if read != UNREAD else None
            if tree is not None:
                return tree
        return None

    def promotion_view(self, repo_id, privacy: str = "full") -> dict | None:
        """5.2 D3: what the loop page offers for one repo (numbers, hashes and fixed sentences only, at every privacy
        level): the record's active version and the ref against it, a running shadow, each approved version with its
        go-live question (and whether it can be shadowed), and each retired version that was once active (a revert
        target). Nothing is offered while a run on the repo is live or a shadow runs (`blocked`)."""
        if not agents_hash(repo_id):
            return None
        repo = self.l.settings().repo(repo_id)
        store, active_commit, active_id = self._record_active(repo_id)
        if store is None:
            return {"repo": repo_id, "readable": False, "active": None, "ref": "unknown",
                    "blocked": "history_unreadable", "shadow": None, "candidates": [], "reverts": []}
        with self._lineage_mu:
            entries = sorted(store.entries.values(), key=lambda e: e["created_seq"], reverse=True)
            active = store.entries.get(active_id) if active_id is not None else None
            active_view = None if active is None else {"id": active["id"], "number": self._number_of(active),
                                                       "commit": active["commit"]}
            approved = [json.loads(json.dumps(e)) for e in entries if e["state"] in ("approved", "shadow")]
            reverts = [{"id": e["id"], "number": self._number_of(e), "commit": e["commit"]} for e in entries
                       if e["state"] == "retired" and e["was_active"] is True and e["id"] != active_id]
            results = json.loads(json.dumps(store.shadow_results))
            in_shadow = store.shadow
        with self._mu:
            live_shadow = dict(self._shadows[repo_id]) if repo_id in self._shadows else None
        blocked = "run_live" if self._repo_live(repo_id) else "shadow_running" if (live_shadow or in_shadow) else None
        shadow = None
        if live_shadow is not None:
            shadow = {"target": live_shadow["target"], "number": live_shadow["number"], "batch": live_shadow["batch"],
                      "items": live_shadow["items"], "needed": live_shadow["needed"], "margin": live_shadow["margin"],
                      "cost_cap_usd": live_shadow["cost_cap"], "spent_usd": round(live_shadow["spent"], 6),
                      "step": ("candidate", "active", "done")[min(int(live_shadow["step"]), 2)]}
        candidates = []
        spec = self._spec_of(repo_id, repo.path) if repo is not None else None
        noun = spec.item_noun_plural if spec is not None else None
        hygiene = self._repo_hygiene(repo_id, spec)  # 5.2 D6: never blocks; the card says it
        for e in approved[:MAX_PROMOTION_VIEW]:
            result = results.get(e["id"])
            plan, reason, sentence = (None, "no_repo", "This repository is not in Settings.") if repo is None else \
                self._shadow_plan(repo_id, repo.path, store, e)
            final = result if result is not None and result["verdict"] != "running" else None
            if final is not None and final["verdict"] in SHADOW_VERDICTS:  # self-review 1: its one shadow is done
                plan, reason = None, "shadowed"
            text, recommend = golive_words(self._number_of(e), self._number_of(active), final, plan, sentence, noun)
            text += self._older_base_line(e, active, entries)  # fix round 6
            candidates.append({"id": e["id"], "number": self._number_of(e), "commit": e["commit"], "state": e["state"],
                               "question": text, "recommend": recommend, "shadow_possible": plan is not None,
                               "no_shadow": None if plan is not None else reason, "result": final})
        return {"repo": repo_id, "readable": True, "active": active_view,
                "ref": self._ref_state(repo.path, active_commit) if repo is not None else "unknown",
                "blocked": blocked, "shadow": shadow, "candidates": candidates, "reverts": reverts[:MAX_PROMOTION_VIEW],
                "hygiene": hygiene,
                # 5.2 D6: the card's own line when the unseen items are worn (never a block; the questions are unchanged)
                "worn": lr.worn_text(noun) if worn_line(hygiene) else None}

    def _older_base_line(self, entry: Mapping, active: Mapping | None, entries: list) -> str:
        """Fix round 6: a candidate whose run started from rules other than the live version's was judged against that
        older base, not against what is live now: one card line says so ("" when its base is the live version's, or
        not known: its run is no longer held)."""
        if active is None or not active.get("tree_hash"):
            return ""
        with self._mu:
            runs = [self.runs.get(a.get("run_id")) for a in entry["appearances"]]
        start = next((r.runner.s.get("run", {}).get("start") for r in runs if r is not None), None)
        base = start.get("tree_hash") if isinstance(start, Mapping) else None
        if not isinstance(base, str) or base == active["tree_hash"]:
            return ""
        number = next((self._number_of(e) for e in entries if e.get("tree_hash") == base), None)
        name = f"version {number}" if number is not None else "an older version"
        return f" Its evidence was against {name}, an older base than the live version."

    def promote_prepare(self, body) -> dict:
        """POST {repo, action: go_live | revert | shadow, target: <version id>, privacy}: the summary Hello is asked to
        approve, under the action's own purpose, with a nonce bound to a new prepare id. Nothing changes here."""
        if not isinstance(body, dict) or set(body) - PROMOTE_PREPARE_KEYS or not {"repo", "action", "target"} <= set(body):
            raise WiringError(400, "invalid request", "The request was not understood.")
        privacy = _privacy(body)
        action, target = body["action"], body["target"]
        if action not in PROMOTE_PURPOSE or not isinstance(target, str) or not lineage._id(target):
            raise WiringError(400, "invalid request", "The action is go_live, revert or shadow, on a version id.")
        repo = self._repo(body["repo"])
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        store, active_commit, active_id = self._record_active(repo.id)
        problem, values = self._promotion_problem(action, repo, store, active_id, target)
        if problem is not None:
            raise WiringError(409, problem[0], problem[1])
        with self._lineage_mu:
            entry = json.loads(json.dumps(store.entries[target]))
            active = json.loads(json.dumps(store.entries[active_id])) if active_id is not None else None
        summary = promotion_summary(action, repo=repo, privacy=privacy, entry=entry, number=self._number_of(entry),
                                    active=active, active_number=self._number_of(active), active_commit=active_commit,
                                    values=values)
        if not summary_bound(summary, target, active_commit) or active_commit == UNKNOWN_ACTIVE:
            raise WiringError(500, "summary refused", "The summary was not built right. Nothing was changed.")
        prepare_id = str(uuid.uuid4())
        purpose = PROMOTE_PURPOSE[action]
        with self._mu:  # 5.2 FX1 (S-L2, E-L2): purge, cap check, nonce and insert under one hold (hello_gate.prepare)
            self._purge()
            if len(self._promotions) >= L.MAX_PENDING:
                raise WiringError(503, "too many pending", "Too many promotions are waiting for Hello.")
            nonce = self.l.presence.issue(purpose, prepare_id)
            if not isinstance(nonce, str) or not L.NONCE_RX.fullmatch(nonce):
                raise WiringError(503, "too many pending", "Too many promotions are waiting for Hello. Try again later.")
            self._promotions[prepare_id] = PendingPromotion(prepare_id, nonce, summary, self.l.mono(), purpose, action,
                                                            repo.id, target, active_id, active_commit, values)
        return {"ok": True, "prepare_id": prepare_id, "nonce": nonce, "summary": summary, "purpose": purpose,
                "action": action, "expires_in_s": L.PREPARE_TTL_S, "presence": True}

    def _promotion_problem(self, action: str, repo, store, active_id, target) -> tuple:
        """((error, message) or None, the values the summary and the re-check use). Run at prepare and again after
        Hello (the commit, under the repo's lock): the record readable, no live run, no shadow, the target in the state
        the move needs (approved for a go-live or a shadow; retired and once active for a revert), and for a shadow its
        plan (sized before any spend)."""
        if store is None:
            if action == "shadow" and self._history_refused(repo.id):  # 5.2 DF-A fix round (S2)
                return ("history unreadable", HISTORY_UNREADABLE), None
            return ("no history", NO_HISTORY), None
        if action == "shadow" and getattr(self.l, "state_unreadable", False):  # 5.2 DF-A
            return ("state unreadable", STATE_UNREADABLE), None
        if self._repo_live(repo.id):
            return ("run live", STOP_THE_RUN), None
        with self._lineage_mu:
            in_shadow = store.shadow
            entry = json.loads(json.dumps(store.entries[target])) if target in store.entries else None
            result = json.loads(json.dumps(store.shadow_results.get(target)))
        if self._shadow_on(repo.id) or in_shadow is not None:
            return ("shadow running", SHADOW_BUSY), None
        if self._ab_on(repo.id) or self._recorded_ab(repo.id) is not None:  # 5.2 D5: no move beside an A/B
            return ("ab running", AB_BUSY), None
        if entry is None:
            return ("not an option", "That version is not in this loop's history. Nothing was changed."), None
        if action in ("go_live", "shadow") and entry["state"] != "approved":
            return ("not an option", "That version is not approved and waiting to go live. Nothing was changed."), None
        if action == "revert" and (entry["state"] != "retired" or entry["was_active"] is not True
                                   or target == active_id):
            return ("not an option", "Only a version that was once active can be put back. Nothing was changed."), None
        values: dict = {"result": result if result is not None and result["verdict"] != "running" else None}
        if action == "shadow" and result is not None and result["verdict"] in SHADOW_VERDICTS:
            return ("not an option", SHADOWED), None  # self-review 1: never shadowed again until one batch passes
        plan, reason, sentence = self._shadow_plan(repo.id, repo.path, store, entry)
        if action == "shadow" and plan is None:
            return ("no shadow", sentence), None
        spec = self._spec_of(repo.id, repo.path)
        values.update(plan=plan, reason=reason, sentence=sentence,
                      noun=spec.item_noun_plural if spec is not None else None,
                      loop_name=spec.name if spec is not None else None,
                      worn=worn_line(self._repo_hygiene(repo.id, spec)) != "")  # 5.2 D6
        return None, values

    def promote_commit(self, body) -> dict:
        """POST {prepare_id, nonce, signature}: the move, once Hello proved it under the prepare's own purpose. Every
        check runs again under the repo's lock (the active commit unchanged, no live run, no shadow, the target's state,
        the shadow result or plan as shown). The record's line is written first (the only source of truth); then the
        mc-loop/active ref follows a go-live or revert (a ref moved by someone else stays as it is: "differs")."""
        if not isinstance(body, dict) or set(body) != {"prepare_id", "nonce", "signature"} \
                or not isinstance(body["prepare_id"], str) or not L.UUID_RX.fullmatch(body["prepare_id"]) \
                or not isinstance(body["nonce"], str) or not L.NONCE_RX.fullmatch(body["nonce"]) \
                or not isinstance(body["signature"], str) or len(body["signature"]) > 2 * L.MAX_SIGNATURE_BYTES:
            raise WiringError(400, "invalid request", "The request was not understood.")
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        with self._mu:
            pending = self._promotions.pop(body["prepare_id"], None)  # single use, whatever happens next
        if pending is None:
            raise WiringError(409, "unknown promotion", "That was not prepared, or was already used.")
        if not hmac.compare_digest(body["nonce"], pending.nonce):
            self.l.presence.prove(pending.purpose, pending.prepare_id, body["nonce"], None, b"")
            raise WiringError(403, "proof refused", "The Windows Hello proof was not accepted.")
        self._proved(pending.purpose, pending.prepare_id, pending.prepare_id, body["nonce"], body["signature"],
                     pending.summary, pending.created_mono)
        if not summary_bound(pending.summary, pending.target, pending.active_commit):
            raise WiringError(500, "summary refused", "The summary was not built right. Nothing was changed.")
        repo = self._repo(pending.repo_id)
        with self._repo_lock(pending.repo_id):
            store, active_commit, active_id = self._record_active(pending.repo_id)
            if store is not None and (active_commit != pending.active_commit or active_id != pending.active_id):
                raise WiringError(409, "stale", ACTIVE_MOVED)
            problem, values = self._promotion_problem(pending.action, repo, store, active_id, pending.target)
            if problem is not None:
                raise WiringError(409, problem[0], problem[1])
            if any(values[k] != pending.values[k] for k in ("result", "plan", "reason")):
                raise WiringError(409, "stale", "The shadow test's result or its fresh items changed since the summary was "
                                                "shown. Nothing was changed: prepare it again.")
            if pending.action == "shadow":
                self._start_shadow(repo, pending)
            else:
                self._promote_line(pending.repo_id, {"action": pending.action, "id": pending.target,
                                                     "active": pending.active_id, "purpose": pending.purpose,
                                                     "shadow": None})
                commit = pending.target.split(":", 1)[0]
                old = self._ref_expect(pending.repo_id, repo.path, pending.active_commit)
                moved = self.loop_git(Path(repo.path), [*NO_HOOKS, "update-ref", "-m",
                                                        f"Mission Control: loop version {pending.action.replace('_', ' ')}",
                                                        ACTIVE_REF, commit, old])
                if getattr(moved, "code", 1) != 0:
                    self.counts["mirror_differs"] += 1  # the record wins; the page says the ref differs
        if pending.action != "shadow":
            self._mark_stale_repo(pending.repo_id)  # E-3: a waiting card on the repo was made against the old active
        self._save(None)  # the lineage head with the state
        _store, now_commit, now_id = self._record_active(pending.repo_id)
        return {"ok": True, "action": pending.action, "target": pending.target, "active": now_id,
                "ref": self._ref_state(repo.path, now_commit)}

    def _ref_expect(self, repo_id: str, repo_path: str, active_commit: str) -> str:
        """The expected old value for a go-live's or revert's update-ref (fix round 9). Normally the record's active
        commit before the move (ZERO_OID: none). A ref left behind on a commit the record once had active (a crash
        between a move's line and its ref move) may be moved on too: that commit is expected. A ref naming anything
        else (moved by an agent or a hand) is never moved: the update-ref then fails and the page says "differs"."""
        normal = active_commit if L.COMMIT_RX.fullmatch(active_commit) else ZERO_OID
        tip = self.loop_git(Path(repo_path), [*loops.GIT_GLOBAL, *NO_HOOKS, "rev-parse", "--verify", "--quiet",
                                              "--end-of-options", ACTIVE_REF])
        out = (getattr(tip, "out", b"") or b"").decode("ascii", "replace").strip()
        if getattr(tip, "code", None) != 0 or not L.COMMIT_RX.fullmatch(out) or out == normal:
            return normal
        with self._lineage_mu:
            store = self._lineage_store(repo_id)
            once = {e["commit"] for e in store.entries.values() if e["was_active"] is True} if store else set()
        return out if out in once else normal

    def _promote_line(self, repo_id: str, data: dict) -> None:
        """One promotion line in the repo's lineage (the record), or 503 with nothing changed."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id)
            if store is None:
                raise WiringError(409, "no history", NO_HISTORY)
            events = [("promotion", self._now(), data)]
            try:
                raw, seq, last = lineage.to_append(store, events)
                self._lineage_append(self._lineage_path(repo_id), raw)
                lineage.advance(store, events, seq, last)
                self._lineage_head(repo_id, store)
            except Exception:  # noqa: BLE001 - nothing moves without its line
                self.counts["lineage_errors"] += 1
                self._mark_incomplete(repo_id)
                self._lineage.pop(self._history_id(repo_id), None)
                logger.warning("loop lineage: a promotion line could not be written; nothing was changed")
                raise WiringError(503, "history write failed", "The loop's history could not be written, so nothing "
                                                               "was changed. Try again.") from None

    def _mark_stale_repo(self, repo_id: str) -> None:
        """E-3 for a go-live or revert: every waiting card on the repo is stale for good (its summary named the old
        active version) and leaves Needs you. No repo lock is held here (a card's decision takes its run's lock first)."""
        with self._mu:
            runs = [r for r in self.runs.values() if r.meta.get("repo_id") == repo_id]
        for run in runs:
            with run.lock:
                card = run.runner.pending_card()
                if card is None or card["id"] in (run.meta.get("stale_cards") or ()):
                    continue
                run.meta["stale_cards"] = [*(run.meta.get("stale_cards") or ()), card["id"]][-100:]
                self._card_event(run, card["id"], card["version"], "superseded")  # (it leaves Needs you)
                self._save(run)

    # --- 5.2 BR: a setup reuses the start version's stored unseen scores ------------------------------------------------
    def _seal(self, entry: Mapping) -> str:
        """The entry's seal: the collector's salted hash of its canonical JSON (every field but the seal). A saved entry
        whose seal does not match was changed outside the collector: it is never reused."""
        body = {k: v for k, v in entry.items() if k != "seal"}
        return self.l.hash_value(UNSEEN_SEAL + json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False))

    def _unseen_ok(self, key_id, entry) -> bool:
        """A stored entry as the state file keeps it: its exact shape, filed under its own key's id, and sealed by this
        collector (a tampered, foreign or half-written entry is dropped: the next setup scores afresh)."""
        try:
            return _unseen_shape_ok(entry) and key_id == unseen_key_id(entry["key"]) \
                and hmac.compare_digest(str(entry["seal"]), self._seal(entry))
        except (TypeError, ValueError):
            return False

    def _dataset_now(self, repo_id: str, pin_hash: str) -> tuple[bool, str | None, int | None]:
        """(known, the pin's dataset version now, its D6 segment number): the hash and segment of the last dataset line
        the repo's record holds for the pin, (None, None) when no eval reported one. Fix round 5: the segment counts, so
        data that goes V1 -> V2 -> V1 is a new segment (its scores from the first V1 are not reused). Not known (False)
        when the record can't be read: nothing is then reused or stored."""
        if not lineage.file_stem(repo_id):
            return False, None, None
        with self._lineage_mu:
            if self._history_id(repo_id) in self._lineage_incomplete:  # review 1: a dataset line may be missing: its last one may be old
                return False, None, None
            try:
                store = self._lineage_store(repo_id)
            except Exception:  # noqa: BLE001 - an unreadable record only means "score afresh"
                store = None
            if store is None:
                return False, None, None
            known = store.datasets.get(pin_hash) or []
            return (True, known[-1]["new"], int(known[-1]["segment"])) if known else (True, None, None)

    def _run_ordinal(self, repo_id: str, run_id: str) -> int | None:
        """The run's number on the loop page (the lineage record's run ordinals; None: not known)."""
        if not lineage.file_stem(repo_id):
            return None
        with self._lineage_mu:
            try:
                store = self._lineage_store(repo_id)
                if store is None:
                    return None
                return timed_run_ordinals(list(store.entries.values()), store.archived_run_starts).get(run_id)
            except Exception:  # noqa: BLE001 - only the words lose the number
                return None

    def _store_unseen(self, run: LoopRun, child: dict, event) -> None:
        """(the run's lock held) After the runner took an eval's end: an unseen scoring of a version (the start version's
        at setup, or a pick's) that the runner kept is stored under its whole key, from this collector's own grader run
        only (never a request body or a file a writer wrote). A version the runner did not score from THIS file (a crash,
        a bad result, a turn-down before scoring) is not stored. Fix round 4: the stored numbers are computed from the
        eval file itself, never copied from the run record. The state file is written by the caller's save."""
        if not isinstance(event, lr.EvalEnded) or event.outcome != "ok" or event.eval_file is None \
                or child.get("split") != "holdout" or child.get(CEILING_KEY) or not isinstance(child.get("version"), int):
            return
        file = event.eval_file
        s = run.runner.s
        version = s["versions"].get(str(child["version"]))
        if version is None or version["tree_hash"] is None or version["scores"]["holdout"] is None \
                or version["holdout_items"] != file.item_averages() or len(file.runs) != s["run"]["repeats"]:
            return
        repo_id, pin_hash = run.meta["repo_id"], run.meta["pin_hash"]
        known, dataset, segment = self._dataset_now(repo_id, pin_hash)  # (this file's dataset line was recorded first)
        if not known:
            return
        try:
            if file.dataset is not None and lineage.dataset_hash(pin_hash, file.dataset.version) != dataset:
                return  # (the record and the file disagree: nothing is stored)
            spec = run.runner.spec
            key = unseen_key(repo_id, pin_hash, dataset, version["tree_hash"], s["run"]["repeats"], spec.eval_model,
                             run.meta["models"]["eval"], segment)
            stats = None
            if version.get("stats") is not None:  # (as the runner's own _stats_scored makes them from this file)
                counts = file.runs[0].slice_items if file.runs else None
                stats = {"slices": lr._slice_means(file), "items": dict(counts) if counts is not None else None,
                         "run_cost": float(file.cost_usd) / max(1, len(file.runs))}
            entry = {"key": key, "run_id": run.run_id, "version": int(version["number"]),
                     "score": float(statistics.fmean(file.values(spec.primary))), "items": dict(file.item_averages()),
                     "passes": dict(file.item_passes()), "stats": stats, "at": float(self._now())}
            entry["seal"] = self._seal(entry)
        except (KeyError, TypeError, ValueError, AttributeError, statistics.StatisticsError):
            return
        if not _unseen_shape_ok(entry):
            return
        key_id = unseen_key_id(key)
        with self._mu:
            old = self.unseen_scores.get(key_id)
            if old is not None and _same_scores(old, entry):
                return  # fix round 6: a replayed delivery keeps the entry (and its seal: a shown summary stays valid)
            self.unseen_scores.pop(key_id, None)  # (newest last: the oldest go first past the limits)
            self.unseen_scores[key_id] = entry
            while len(self.unseen_scores) > MAX_UNSEEN_SCORES:
                self.unseen_scores.pop(next(iter(self.unseen_scores)))
            _trim_unseen(self.unseen_scores)
            self.counts["unseen_stored"] += 1

    def _reusable(self, repo_id: str, pin_hash: str, tree_hash: str, repeats: int, spec: "loops.LoopSpec",
                  grader_model: str) -> tuple[str, dict] | None:
        """(never under _mu: it reads the lineage record first) The stored entry for exactly this key: the grader pin,
        the pin's dataset version now, the start version's tree, R and the eval model. A partial match never reuses.
        (key id, a copy of the entry), or None: score the start version afresh."""
        known, dataset, segment = self._dataset_now(repo_id, pin_hash)
        if not known:
            return None
        key_id = unseen_key_id(unseen_key(repo_id, pin_hash, dataset, tree_hash, repeats, spec.eval_model,
                                          grader_model, segment))
        with self._mu:
            entry = self.unseen_scores.get(key_id)
            entry = copy.deepcopy(entry) if entry is not None else None
        if entry is None or not self._unseen_ok(key_id, entry):
            return None
        if len(entry["items"]) != spec.splits["holdout"]:  # review 5: the runner's own check, so the promise holds
            return None
        return key_id, entry

    def _may_reuse(self, repo_id: str, pin_hash: str, spec: "loops.LoopSpec", starts: set) -> bool:
        """(never under _mu) Whether a stored entry could serve the smallest launch (R = 1) on this pin with its data now:
        the launch options' hint only (never a check). Fix round 7: only an entry for a version the launch can start
        from (`starts`: the harness hashes of the newest commit and the approved version), under the loop's own eval
        model as both models (the launch's default), and a whole scoring of the unseen items."""
        known, dataset, segment = self._dataset_now(repo_id, pin_hash)
        if not known or not starts:
            return False
        want = unseen_key(repo_id, pin_hash, dataset, "", 1, spec.eval_model, spec.eval_model, segment)
        with self._mu:
            return any(e["key"]["tree_hash"] in starts and len(e["items"]) == spec.splits["holdout"]
                       and all(e["key"][k] == want[k] for k in UNSEEN_KEY_FIELDS if k != "tree_hash")
                       for e in self.unseen_scores.values())

    def _reuse_at_commit(self, v: Mapping) -> dict | None:
        """(never under _mu) The commit's reuse: only what the signed summary promised (its key id and seal), and only if
        that very entry is still stored and still matches the whole key now. A summary that promised no reuse gets none
        (the summary said the setup takes its looks). A promised entry that is gone or changed refuses the commit: the
        user prepares again, and that summary then says the setup scores afresh. Nothing was started."""
        if v.get("reuse_key") is None:
            return None
        try:
            spec = loops.parse_loop_spec(v["loop_json"].encode("utf-8"))
        except loops.LoopError:
            spec = None
        found = None if spec is None else self._reusable(v["repo_id"], v["pin_hash"], v["start"]["tree_hash"],
                                                           v["repeats"], spec, v["models"]["eval"])
        if found is None or found[0] != v["reuse_key"] or not hmac.compare_digest(found[1]["seal"], v["reuse_seal"]):
            raise WiringError(409, "settings changed", REUSE_GONE)
        return self._reuse_record(v["repo_id"], found[1])

    def _reuse_record(self, repo_id: str, entry: Mapping) -> dict:
        """The run spec's `reuse` (loop_runner.REUSE_SCHEMA) from a stored entry, with the source run's page number."""
        key = entry["key"]
        return {"run_id": entry["run_id"], "run": self._run_ordinal(repo_id, entry["run_id"]),
                "tree_hash": key["tree_hash"], "repeats": key["repeats"], "pin_hash": key["pin_hash"],
                "eval_model": key["eval_model"], "dataset": key["dataset"], "score": entry["score"],
                "items": dict(entry["items"]),
                "passes": dict(entry["passes"]), "stats": copy.deepcopy(entry["stats"])}

    # --- 5.2 D6: unseen-set hygiene (plan §9): look warnings and the dataset's segments ---------------------------------
    def _holdout_looks(self, repo_id: str, pin_hash: str, record: int | None = None) -> int:
        """The unseen looks under (repo, pin) now, D3's accounting counted once: the repo's record of earlier runs and
        A/Bs (`looks`) plus each run not yet folded into it (a run adds its own looks there when it ends).
        5.2 DF-A (security 1): never below what the lineage record proves (`_record_looks`; a caller that holds _mu
        passes it, read before), and the same for every id of the repo (a salt reset's carried id: `aliases`)."""
        if record is None:
            record = self._record_looks(repo_id, pin_hash)
        with self._mu:
            ids = self._ids_of(repo_id)
            live = [r for r in self.runs.values() if r.meta.get("repo_id") in ids
                    and r.meta.get("pin_hash") == pin_hash and not r.meta.get("run_ended")]
            totals = {i: int((self.looks.get(f"{i}:{pin_hash}") or {}).get("holdout", 0)) for i in ids}
        started = []  # 5.2 DF-A fix round (M1): a live run's own looks on the count it started from (floored)
        for r in live:
            own = int(r.runner.s["looks"].get(pin_hash, {}).get("holdout", 0))
            totals[r.meta["repo_id"]] += own
            started.append(int((r.runner.s["run"].get("prior_looks") or {}).get("holdout", 0)) + own)
        return min(lr.MAX_LOOKS, max([int(record), *totals.values(), *started]))

    def _ids_of(self, repo_id: str) -> list[str]:
        """5.2 DF-A (security 2a): the repo's id and every id a salt reset carried its counts to or from (one loop repo,
        one count: the largest of them)."""
        with self._mu:
            return [repo_id, *[i for i in self.aliases.get(repo_id, ()) if i != repo_id]]

    def _record_looks(self, repo_id: str, pin_hash: str) -> int:
        """5.2 DF-A (security 1): the unseen looks the lineage record proves under (repo, pin), over every id of the repo
        (0 without a record). Takes the lineage lock: never called with _mu held (callers that hold it read this first)."""
        best = 0
        for i in self._ids_of(repo_id):
            with self._lineage_mu:
                store = self._lineage_store(i) if lineage.file_stem(i) else None
                best = max(best, lineage.record_looks(store, pin_hash))
        return best

    def _last_pin_looks(self, repo_id: str, pin_hash: str) -> int | None:
        """FX1 fix round (S1): the unseen looks under the repo's last other pin (the newest kept run's pin that is not
        `pin_hash`), or None when there is none or it took none."""
        with self._mu:
            others = sorted((float(r.meta.get("created_wall") or 0), r.meta.get("pin_hash")) for r in self.runs.values()
                            if r.meta.get("repo_id") == repo_id and r.meta.get("pin_hash") not in (None, pin_hash))
        if not others:
            return None
        return self._holdout_looks(repo_id, others[-1][1]) or None

    def _shadow_waiting(self, repo_id: str, store: "lineage.Store") -> bool:
        """A shadow is waiting for fresh items: one runs (or the record says so), or a version is approved and waiting to
        go live with no finished shadow yet (the split script's new days go to its batches first, plan §9)."""
        with self._mu:
            if repo_id in self._shadows:
                return True
        if store.shadow is not None:
            return True
        spec = self._spec_of(repo_id, self._repo(repo_id).path)  # D6 review 8: no shadow block, no shadow can wait
        if spec is None or spec.shadow is None:
            return False
        return any(e["state"] == "approved" and (store.shadow_results.get(e["id"]) or {}).get("verdict")
                   in (None, "running") for e in store.entries.values())

    def _dataset_seen(self, repo_id: str, pin_hash: str, report: "loops.DatasetReport", own: int,
                      version: int | None) -> None:
        """An eval file reported its data's export version. Nothing when it is the pin's version now. Else one dataset
        line: `seen` (the pin's first: every earlier look counts to it) or `changed`, a new segment starting at the pin's
        unseen looks now less this eval's own (it scored the new data), with its reason and the counts the grader sent.
        Moved former unseen items carry the old segment's looks (`looks_carried`); not reported: not reported. Never
        raises: a line that can't be written is counted and logged; the next eval with the version tries again."""
        if not lineage.file_stem(repo_id):
            return
        with self._lineage_mu:
            try:
                store = self._lineage_store(repo_id)
                if store is None:
                    return
                new = lineage.dataset_hash(pin_hash, report.version)
                known = store.datasets.get(pin_hash) or []
                last = known[-1] if known else None
                if last is not None and last["new"] == new:
                    return
                nr = lineage.NOT_REPORTED
                counts = {k: nr if getattr(report, k) is None else int(getattr(report, k))
                          for k in ("moved_from_unseen", "new_items", "to_shadow")}
                if last is None:
                    data = {"action": "seen", "old": None, "segment": 1, "reason": None, "looks_at": 0,
                            "looks_carried": nr}
                else:
                    start = max(int(last["looks_at"]), self._holdout_looks(repo_id, pin_hash) - max(0, int(own)))
                    moved = counts["moved_from_unseen"]
                    carried = nr if moved == nr else (start - int(last["looks_at"]) if moved > 0 else 0)
                    data = {"action": "changed", "old": last["new"], "segment": int(last["segment"]) + 1,
                            "reason": loop_gates.dataset_reason(report.reason, report.moved_from_unseen,
                                                                report.new_items),
                            "looks_at": start, "looks_carried": carried}
                data.update(pin_hash=pin_hash, new=new, version=version, **counts,
                            shadow_waiting=self._shadow_waiting(repo_id, store))
                events = [("dataset", self._now(), data)]
                raw, seq, last_hash = lineage.to_append(store, events)
                self._lineage_append(self._lineage_path(repo_id), raw)
                lineage.advance(store, events, seq, last_hash)
                self._lineage_head(repo_id, store)
                self.counts["dataset_changes"] += 1
            except Exception:  # noqa: BLE001 - the history must never break a run, a shadow or an A/B
                self.counts["lineage_errors"] += 1
                self._mark_incomplete(repo_id)
                self._lineage.pop(self._history_id(repo_id), None)
                logger.warning("loop lineage: a dataset line could not be written; the next eval tries again")

    def _hygiene(self, repo_id, pin_hash: str | None, spec: "loops.LoopSpec | None",
                 store: "lineage.Store | None" = None) -> dict | None:
        """The look warning for (repo, pin): lineage.hygiene_view over the record's segments and the looks now. None
        without a pin or spec. Numbers, a fixed state and a fixed line only, the same at every privacy level."""
        if spec is None or not isinstance(pin_hash, str) or not agents_hash(repo_id):
            return None
        with self._lineage_mu:
            if store is None:
                store = self._lineage_store(repo_id) if lineage.file_stem(repo_id) else None
            total = self._holdout_looks(repo_id, pin_hash)
            return lineage.hygiene_view(store, pin_hash, total, int(spec.splits["holdout"]), spec.look_limits,
                                        spec.item_noun_plural, readable=store is not None)

    def _repo_hygiene(self, repo_id, spec: "loops.LoopSpec | None") -> dict | None:
        """The look warning at the repo's last pin (the go-live card's), or None when the pin or its spec is unknown."""
        pin = self.pins.get(repo_id) if isinstance(repo_id, str) else None
        pin_hash = self._pin_hash_of(repo_id, pin) if pin is not None else None
        return self._hygiene(repo_id, pin_hash, spec)

    def _worn(self, run: LoopRun, store: "lineage.Store | None" = None) -> list[dict]:
        """The run's "unseen items worn" advice (none, or one: lr.worn_advice). Reads only the run's meta and its spec,
        which never change, so no run lock is needed."""
        return lr.worn_advice(run.run_id, self._hygiene(run.meta.get("repo_id"), run.meta.get("pin_hash"),
                                                        run.runner.spec, store), run.runner.spec.item_noun_plural)

    def _record_worn(self, repo_id: str, pin_hash: str | None) -> None:
        """After looks counted outside a run (an A/B): the worn advice of the repo's newest run on that grader pin (D6
        review 7), recorded once per change (the advice id leaves the look count out). Never raises; a failed write is
        tried again at the next save."""
        with self._mu:
            runs = sorted((r for r in self.runs.values() if r.meta.get("repo_id") == repo_id
                           and r.meta.get("pin_hash") == pin_hash),
                          key=lambda r: float(r.meta.get("created_wall") or 0.0), reverse=True)
        if not runs:
            return
        run = runs[0]
        with self._lineage_mu:
            try:
                store = self._lineage_store(repo_id)
                if store is None:
                    return
                events = lineage.plan_outer(store, run.run_id, run.meta["pin_hash"], [], self._worn(run, store),
                                            self._now())
                if not events:
                    return
                raw, seq, last = lineage.to_append(store, events)
                self._lineage_append(self._lineage_path(repo_id), raw)
                lineage.advance(store, events, seq, last)
                self._lineage_head(repo_id, store)
            except Exception:  # noqa: BLE001
                self.counts["lineage_errors"] += 1
                self._mark_incomplete(repo_id)
                self._lineage.pop(self._history_id(repo_id), None)
                logger.warning("loop lineage: an advice line could not be written; it is tried again later")

    # --- the shadow (a new live path: two evals on one fresh batch, one at a time, under its cost cap) -----------------
    def _start_shadow(self, repo, pending: PendingPromotion) -> None:
        plan = pending.values["plan"]
        numbers = {"pin_hash": plan["pin_hash"], "tree": plan["tree"], "batch": plan["batch"], "items": plan["items"],
                   "needed": plan["needed"], "margin": plan["margin"], "cost_cap_usd": plan["cost_cap"],
                   "spent_usd": 0.0, "verdict": "running", "mean_diff": None, "lower": None}
        self._promote_line(repo.id, {"action": "shadow_started", "id": pending.target, "active": pending.active_id,
                                     "purpose": pending.purpose, "shadow": numbers})
        with self._lineage_mu:
            store = self._lineage_store(repo.id)
            number = self._number_of(store.entries.get(pending.target)) if store is not None else None
        sh = {"id": str(uuid.uuid4()), "repo_id": repo.id, "repo_path": repo.path, "target": pending.target,
              "number": number, "commits": [pending.target.split(":", 1)[0], pending.active_commit],
              "active": pending.active_id, "pin": plan["pin"], "pin_hash": plan["pin_hash"], "tree": plan["tree"],
              "batch": plan["batch"], "spent_about": False,
              "items": plan["items"], "needed": plan["needed"], "margin": plan["margin"], "cost_cap": plan["cost_cap"],
              "direction": plan["direction"], "primary": plan["primary"],
              "noise": loop_gates.ShadowNoise(*plan["noise"]), "spent": 0.0, "step": 0, "scores": [None, None],
              "per_item": plan["estimate"] / (2 * plan["items"]),
              "child": None, "live": None, "ending": None}
        with self._mu:
            self._shadows[repo.id] = sh
        self.counts["shadows_started"] += 1

    def _shadow_dir(self, repo_id: str) -> Path:
        return self.l.folder / LOOPS_DIR / SHADOW_DIR.format(stem=lineage.file_stem(repo_id))

    def _tick_shadows(self) -> None:
        with self._mu:
            shadows = list(self._shadows.items())
        for repo_id, sh in shadows:
            with self._repo_lock(repo_id):
                with self._mu:
                    if self._shadows.get(repo_id) is not sh:
                        continue
                try:
                    self._tick_shadow(repo_id, sh)
                except Exception:  # noqa: BLE001 - a shadow that breaks ends as failed; the active version stays
                    logger.warning("loop shadow: a shadow step failed; the shadow ends (the active version stays)")
                    self._end_shadow(repo_id, sh, "failed")

    def _tick_shadow(self, repo_id: str, sh: dict) -> None:
        if sh["ending"] is not None:  # its end line could not be written yet: tried again
            self._end_shadow(repo_id, sh, sh["ending"]["verdict"], sh["ending"])
            return
        child = sh["child"]
        if child is not None:
            live = sh["live"]
            if not self._exited(child, live):
                if child.get("killed"):
                    return
                running = self._shadow_running_cost(sh, child)
                child["running"] = max(float(child.get("running") or 0.0), running)  # 5.2 D3q: the last one read
                if self.l.mono() - child["started_mono"] >= self.l.settings().wall_s:
                    child["killed"] = "limit"
                elif sh["spent"] + running >= sh["cost_cap"]:
                    child["killed"], child["charge"] = "cap", running  # stopped at the cap, not after it
                if child.get("killed") and live is not None:
                    self.l.jobs.terminate(live.job)
                return
            code = live.process.poll() if live is not None and live.process is not None else None
            scores, cost = self._read_shadow_eval(sh, child, code)
            if child.get("killed"):  # 5.2 D3q (L2): a killed eval is charged its calls in flight too
                cost = self._charge_kill(sh, child)
            self._cleanup_shadow_child(sh)
            sh["spent"] += cost if cost is not None else (child.get("charge") or 0.0)  # (unknown: the estimate)
            if child.get("killed") == "cap" or sh["spent"] > sh["cost_cap"]:
                self._end_shadow(repo_id, sh, "over_cap")
                return
            if scores is None:
                self._end_shadow(repo_id, sh, "failed")
                return
            sh["scores"][sh["step"]] = scores
            sh["step"] += 1
        if sh["step"] >= 2:
            try:
                result = loop_gates.non_inferiority(sh["scores"][0], sh["scores"][1], margin=sh["margin"],
                                                    direction=sh["direction"], noise=sh["noise"])
            except loops.LoopError:
                self._end_shadow(repo_id, sh, "failed")
                return
            self._end_shadow(repo_id, sh, "no_worse" if result.no_worse else "worse", result=result)
            return
        if sh["spent"] >= sh["cost_cap"] or (sh["step"] == 1 and 2 * sh["spent"] > sh["cost_cap"]):
            self._end_shadow(repo_id, sh, "over_cap")  # (self-review 2: the second eval would cost about the first's)
            return
        if not self._reserve_side():
            return  # a run slot frees up later
        try:
            self._spawn_shadow_eval(repo_id, sh)
        finally:
            self._release_side()

    def _shadow_running_cost(self, sh: dict, child: dict) -> float:
        """What a running shadow eval has spent so far, honest with what is known. The grader contract: it writes its
        running cost to --out while it runs (`cost_usd`, and the items scored so far). With that, the larger of the
        written cost and the items written x the cost per item. A grader that writes nothing until its end: the time
        estimate, one item a second (SHADOW_ITEM_S) x the cost per item, so a silent eval can't run past the cap."""
        out = Path(child["out"])
        written, done = partial_cost(out), partial_items(out)
        if written is not None or done is not None:
            return max(written or 0.0, (done or 0) * sh["per_item"])
        elapsed = max(0.0, float(self.l.mono()) - child["started_mono"])
        return elapsed / SHADOW_ITEM_S * sh["per_item"]

    def _shadow_kill_charge(self, sh: dict, child: dict) -> tuple[float, bool]:
        """5.2 D3q (L2): (what a killed shadow eval is charged, whether that is only "about"). A kill (an early end, the
        cap, the time limit, a crash of the tick) stops calls already paid for: the last running cost read plus each
        call the running file says is in flight (`model_calls_started` minus `model_calls`) at the cost per item, never
        less than the last running cost. A file that says nothing about calls in flight: the last running cost, "about"
        (a call in flight may be missing). No file yet: the time estimate, "about"."""
        running = max(float(child.get("running") or 0.0), self._shadow_running_cost(sh, child))
        flight = calls_in_flight(Path(child["out"]))
        if flight is None:
            return running, True
        return running + flight * sh["per_item"], False

    def _charge_kill(self, sh: dict, child: dict) -> float:
        """The kill charge (see _shadow_kill_charge), with the shadow marked "about" when it is one."""
        charge, about = self._shadow_kill_charge(sh, child)
        if about:
            sh["spent_about"] = True
        return charge

    def _spawn_shadow_eval(self, repo_id: str, sh: dict) -> None:
        """One shadow eval: the frozen grader exported at the repo's pin (its hash checked), the version's harness/ at
        its commit, `--split shadow --batch B --repeat 1`, in an anonymous kill-on-close job (lost at a restart, which
        ends the shadow as failed). Like a loop eval, no file of it is read but the eval file."""
        folder = self._shadow_dir(repo_id)
        self.l.ensure_folder()
        (self.l.folder / LOOPS_DIR).mkdir(exist_ok=True)
        loops.remove_tree(folder)
        folder.mkdir()
        for sub in ("exports", "work", "out", "temp"):
            (folder / sub).mkdir()
        # 5.2 D3q (self-review 3): what the shadow spent before this eval (a finished first eval lives only in memory),
        # so a restart while this eval runs charges both (_leftover_charge); counts only
        (folder / SHADOW_SPENT_FILE).write_text(json.dumps({"spent_usd": round(float(sh["spent"]), 6)}),
                                                encoding="utf-8")
        repo, git = Path(sh["repo_path"]), self.loop_git
        cli = self.l.cli()
        if cli is None or self.python is None:
            raise WiringError(503, "no cli", "The Claude CLI was not found.")
        launch_id = str(uuid.uuid4())
        exports = folder / "exports"
        grader = loops.export_grader(git, repo, sh["pin"], exports, expect_hash=sh["pin_hash"])
        harness = loops.export_harness(git, repo, sh["commits"][sh["step"]], exports)
        data = exports / "data"
        saved_jobs.export_tree(self.l.git, repo, sh["pin"], ("data/train", "data/dev"), data)
        out_path = folder / "out" / f"{launch_id}.json"
        argv = [self.python, "-I", str(grader.root / "immutable" / "eval.py"), "--harness", str(harness.harness),
                "--split", loops.SHADOW_SPLIT, "--batch", str(int(sh["batch"])), "--out", str(out_path), "--repeat", "1",
                "--data", str(data / "data"), "--cli", str(cli[0])]
        env = model_env(os.environ if self.l.env is None else self.l.env, folder / "temp", None)
        env.update(self.child_env_extra)
        jobs = self.l.jobs
        if self.l._breakaway is None:
            self.l._breakaway = jobs.breakaway()
        job = jobs.create(job_name(launch_id), named=False)
        try:
            jobs.kill_on_close(job)
            with open(folder / f"{launch_id}.out", "xb") as out:
                spawned = jobs.spawn(argv, cwd=str(folder / "work"), env=env, stdout=out, job=job,
                                     flags=self.l._breakaway.flag)
        except BaseException:
            jobs.terminate(job)
            jobs.close(job)
            raise
        stdin = getattr(spawned.process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except OSError:
                pass
        sh["live"] = Live(job, spawned.process)
        sh["child"] = {"launch_id": launch_id, "pid": spawned.pid, "created": spawned.created, "out": str(out_path),
                       "started_mono": float(self.l.mono()), "killed": None}
        self.counts["shadow_evals"] += 1

    def _read_shadow_eval(self, sh: dict, child: dict, code) -> tuple[dict | None, float | None]:
        """(item -> score, the eval's cost) of a finished shadow eval, or (None, its partial cost)."""
        out = Path(child["out"])
        if code == 0 and not child.get("killed") and out.is_file() and out.stat().st_size <= MAX_EVAL_OUT:
            try:
                with open(out, "rb") as handle:
                    raw = handle.read(MAX_EVAL_OUT + 1)
                file = loops.read_eval_file(raw, split=loops.SHADOW_SPLIT, primary=sh["primary"], runs=1,
                                            items=sh["items"])
                if file.dataset is not None:  # 5.2 D6: fresh items are no look at the unseen ones
                    self._dataset_seen(sh["repo_id"], sh["pin_hash"], file.dataset, 0, None)
                return file.item_scores(0), float(file.cost_usd)
            except (OSError, loops.LoopError):
                pass
        return None, partial_cost(out)

    def _cleanup_shadow_child(self, sh: dict) -> None:
        live, sh["live"], sh["child"] = sh["live"], None, None
        if live is not None:
            try:
                self.l.jobs.terminate(live.job)
                self.l.jobs.close(live.job)
            except Exception:  # noqa: BLE001
                pass
        loops.remove_tree(self._shadow_dir(sh["repo_id"]))

    def _end_shadow(self, repo_id: str, sh: dict, verdict: str, numbers: dict | None = None, result=None) -> None:
        """The shadow's end line (its result, or why it has none), written to the record; the version goes back to
        `approved` and the active version stays. A line that can't be written is tried again on the next tick (the
        record still says "shadow", so nothing goes live meanwhile)."""
        child = sh.get("child")
        if child is not None and numbers is None:  # 5.2 D3q (L2): an eval still running is killed: its spend counts
            try:
                sh["spent"] += self._charge_kill(sh, child)
            except Exception:  # noqa: BLE001 - the end is never lost over its charge: the last running cost, "about"
                sh["spent"] += float(child.get("running") or 0.0)
                sh["spent_about"] = True
        self._cleanup_shadow_child(sh)
        if numbers is None:
            numbers = {"pin_hash": sh["pin_hash"], "batch": sh["batch"], "items": sh["items"], "needed": sh["needed"],
                       "margin": sh["margin"], "cost_cap_usd": sh["cost_cap"], "spent_usd": round(sh["spent"], 6),
                       "verdict": verdict, "mean_diff": None if result is None else round(result.mean_diff, 6),
                       "lower": None if result is None else round(result.lower, 6)}
            if sh.get("tree") is not None:  # 5.2 D3q (L3): the batch is keyed on the days
                numbers["tree"] = sh["tree"]
            if sh.get("spent_about"):  # 5.2 D3q (L2): a kill's charge with no count of calls in flight
                numbers["spent_about"] = True
        try:
            self._promote_line(repo_id, {"action": "shadow_ended", "id": sh["target"], "active": sh["active"],
                                         "purpose": None, "shadow": numbers})
        except WiringError:
            sh["ending"] = numbers
            return
        with self._mu:
            if self._shadows.get(repo_id) is sh:
                del self._shadows[repo_id]
        self.counts["shadows_ended"] += 1
        self._save(None)

    def _end_leftover_shadows(self, only: str | None = None) -> None:
        """At the collector's start (every repo) or a stop (`only` that repo): a shadow the record says is running with
        no shadow in memory has no live eval any more (kill-on-close), so it ends as failed (the active version stays;
        the user may shadow again on the next batch). Each repo under its own lock: a shadow being started there (its
        line written, its memory not yet set, under that lock) is never taken for a leftover (fix round 4)."""
        for repo in self.l.settings().repos:
            if only is not None and repo.id != only:
                continue
            with self._repo_lock(repo.id):
                with self._mu:
                    if repo.id in self._shadows:
                        continue
                with self._lineage_mu:
                    store = self._lineage_store(repo.id) if lineage.file_stem(repo.id) else None
                    target = store.shadow if store is not None else None
                    started = json.loads(json.dumps(store.shadow_results.get(target))) if target is not None else None
                    active = store.active if store is not None else None
                if target is None or started is None:
                    continue
                try:  # 5.2 D3q (L2): its eval's spend up to the kill
                    charge = self._leftover_charge(repo, started)
                except Exception:  # noqa: BLE001 - the end is never lost over its charge
                    charge = {"spent_about": True}
                ended = {**started, "verdict": "failed", **charge}
                try:
                    self._promote_line(repo.id, {"action": "shadow_ended", "id": target, "active": active,
                                                 "purpose": None, "shadow": ended})
                except WiringError:
                    continue
                loops.remove_tree(self._shadow_dir(repo.id))

    def _leftover_charge(self, repo, started: Mapping) -> dict:
        """5.2 D3q (L2): what a shadow killed with the last collector (kill-on-close) is charged at the next start: its
        eval's running file, still in the shadow's folder (the only file of it read), as a kill (the running cost plus
        the calls in flight, at the loop's eval cost per item), added to the spend its record holds. Nothing readable:
        no charge, "about". An eval that finished before the restart (memory only) is read back from the folder's
        spent.json (self-review 3); a folder without a readable one: "about"."""
        before = None
        try:
            with open(self._shadow_dir(repo.id) / SHADOW_SPENT_FILE, "rb") as handle:
                doc = json.loads(handle.read(4096).decode("utf-8"))
            value = doc.get("spent_usd") if isinstance(doc, dict) else None
            before = float(value) if _num_ok(value, 0, 1000) else None
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            before = None
        out_dir = self._shadow_dir(repo.id) / "out"
        try:
            files = sorted(p for p in out_dir.iterdir() if p.is_file() and p.suffix == ".json")
        except OSError:
            files = []
        spec = self._spec_of(repo.id, repo.path)
        per_item = lr.EVAL_ITEM_USD.get(spec.eval_model if spec is not None else None, max(lr.EVAL_ITEM_USD.values()))
        out = files[-1] if len(files) == 1 else None
        written, done = (partial_cost(out), partial_items(out)) if out is not None else (None, None)
        flight = calls_in_flight(out) if out is not None else None
        running = max(written or 0.0, (done or 0) * per_item)
        charge = running + (flight or 0) * per_item + (before or 0.0)
        about = flight is None or before is None or bool(started.get("spent_about"))
        return {"spent_usd": round(float(started["spent_usd"]) + charge, 6), **({"spent_about": True} if about else {})}

    def _recorded_shadow(self, repo_id: str) -> str | None:
        """The version the repo's record says is in shadow, or None."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id) if lineage.file_stem(repo_id) else None
            return store.shadow if store is not None else None

    def shadow_stop(self, body) -> dict:
        """POST {repo}: end the repo's shadow early (no Hello: nothing goes live; the active version stays)."""
        if not isinstance(body, dict) or set(body) != {"repo"} or not isinstance(body["repo"], str) \
                or not agents_hash(body["repo"]):
            raise WiringError(400, "invalid request", "The request was not understood.")
        repo_id = body["repo"]
        with self._repo_lock(repo_id):
            with self._mu:
                sh = self._shadows.get(repo_id)
            if sh is None:  # self-review 5: one only the record still holds (its end at the restart not written)
                if self._recorded_shadow(repo_id) is None:
                    raise WiringError(409, "no shadow", "No shadow test is running on this repository.")
                self._end_leftover_shadows(only=repo_id)
                if self._recorded_shadow(repo_id) is not None:
                    raise WiringError(503, "history write failed", "The loop's history could not be written, so the "
                                                                   "shadow test is still recorded. Try again.")
                return {"ok": True, "repo": repo_id, "status": "ended_early"}
            if sh["ending"] is not None:  # fix round 5: its end (a verdict, maybe) is not recorded yet: kept, not replaced
                raise WiringError(503, "history write failed", "The shadow test's end could not be written yet, so "
                                                               "nothing is recorded. Try again.")
            self._end_shadow(repo_id, sh, "ended_early")
        return {"ok": True, "repo": repo_id, "status": "ended_early"}

    # --- 5.2 D5: A/B (plan §8): two versions scored paired on the same items of one split, under a cost cap -------------
    def _ab_on(self, repo_id: str) -> bool:
        with self._mu:
            return repo_id in self._abs

    def _recorded_ab(self, repo_id: str) -> str | None:
        """The A/B the repo's record says is running (its id), or None."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id) if lineage.file_stem(repo_id) else None
            return store.ab if store is not None else None

    def _ab_noise(self, store: "lineage.Store", ids: tuple, dev_items: int, pin_hash: str) -> float | None:
        """(the lineage lock held) The check re-runs' spread the loop already measured: the newest noise-floor gate's
        sigma_run of version A or B, else of any version in the repo's record (newest first), from appearances under
        the plan's grader pin only (fix round M2: another pin's grader may score with another spread); None: no unseen
        look has been judged under this pin yet, so the bar can't be set."""
        own = [store.entries[i] for i in ids if i in store.entries]
        rest = sorted((e for e in store.entries.values() if e["id"] not in ids), key=lambda e: e["created_seq"],
                      reverse=True)
        for entry in [*own, *rest]:
            for appearance in reversed(entry["appearances"]):
                if appearance.get("pin_hash") != pin_hash:
                    continue
                gates = appearance.get("gates")
                noise = loop_gates.shadow_noise(gates, dev_items) if isinstance(gates, list) else None
                if noise is not None:
                    return noise.sigma_run
        return None

    def _ab_problem(self, repo, store, a: str, b: str, split: str) -> tuple:
        """((error, message) or None, the plan): run at prepare and again after Hello (under the repo's lock). The repo
        free (no live run, no shadow, no other A/B: one per repo), both versions in the record, the split one of
        loop_gates.AB_SPLITS, the grader pin known, the noise known, and the estimate within the cost cap."""
        if store is None:
            if split == "holdout" and self._history_refused(repo.id):  # 5.2 DF-A fix round (S2)
                return ("history unreadable", HISTORY_UNREADABLE), None
            return ("no history", NO_HISTORY), None
        if getattr(self.l, "state_unreadable", False):  # 5.2 DF-A
            return ("state unreadable", STATE_UNREADABLE), None
        run_live = self._repo_live(repo.id)
        if run_live:
            return ("run live", STOP_THE_RUN), None
        with self._lineage_mu:
            recorded_shadow, recorded_ab = store.shadow, store.ab
            known = a in store.entries and b in store.entries
            numbers = (self._number_of(store.entries.get(a)), self._number_of(store.entries.get(b)))
        if self._shadow_on(repo.id) or recorded_shadow is not None:
            return ("shadow running", SHADOW_BUSY), None
        if self._ab_on(repo.id) or recorded_ab is not None:
            return ("ab running", AB_BUSY), None
        if a == b or not known:
            return ("not an option", "Pick two different versions from this loop's history. Nothing was started."), None
        for number, vid in zip(numbers, (a, b)):  # fix round L1: a commit pruned from the loop repo since it was recorded
            try:
                loops.resolve_commit(self.loop_git, Path(repo.path), vid.split(":", 1)[0])
            except loops.LoopError:
                which = f"Version {number}'s" if number is not None else "A chosen version's"
                return ("commit missing", f"{which} commit is no longer in the loop repository, so it can't be "
                                          "scored. Nothing was started."), None
        spec = self._spec_of(repo.id, repo.path)
        pin = self.pins.get(repo.id)
        pin_hash = self._pin_hash_of(repo.id, pin) if pin is not None else None
        if spec is None or pin_hash is None:
            return ("no pin", "This loop's grader pin could not be read: an A/B isn't possible now."), None
        with self._lineage_mu:
            sigma_run = self._ab_noise(store, (a, b), spec.splits["dev"], pin_hash)
        if sigma_run is None:
            return ("no noise", "No unseen look has been judged under this loop's grader pin yet, so the noise bar is "
                                "not known: run the loop first. Nothing was started."), None
        if split == "holdout":  # 5.2 FX1: both scorings are unseen looks, so both must fit under the pin's hard cap
            looks, cap = self._holdout_looks(repo.id, pin_hash), loop_gates.unseen_cap(spec.splits["holdout"],
                                                                                        spec.look_limits)
            try:
                _unseen_room_or_refuse(looks, 2 * loop_gates.AB_REPEATS, cap, "this A/B")
            except WiringError as refused:
                return (refused.error, refused.message), None
        items = spec.splits[split]
        per_item = lr.EVAL_ITEM_USD.get(spec.eval_model, max(lr.EVAL_ITEM_USD.values()))
        ab_estimate = 2 * loop_gates.AB_REPEATS * items * per_item
        ab_cap = loop_gates.AB_COST_CAP_USD
        if ab_estimate > ab_cap:
            return ("over cap", f"An A/B on the {items} {AB_SPLIT_WORDS[split]} {spec.item_noun_plural} would cost "
                                f"about {_money(ab_estimate)}, over its {_money(ab_cap)} cap. Nothing was started."), None
        plan = {"pin": pin, "pin_hash": pin_hash, "split": split, "items": items, "cost_cap": ab_cap,
                "estimate": round(ab_estimate, 6), "direction": spec.direction, "primary": spec.primary,
                "margin": float(spec.budgets["fixed_margin"]), "sigma_run": sigma_run, "dev_items": spec.splits["dev"],
                "noun": spec.item_noun_plural, "loop_name": spec.name, "numbers": list(numbers)}
        return None, plan

    def ab_prepare(self, body) -> dict:
        """POST {repo, a, b, split: dev | holdout, privacy}: the summary Hello is asked to approve for an A/B of version
        B against version A, under its own purpose (mc-ab-v1), with a nonce bound to a new prepare id. Nothing starts
        here. Not reachable from an agent's own channels (not a launch request key, not a hook event, not a desk
        command); the app key is not a barrier (AS), which is why the start needs Hello."""
        if not isinstance(body, dict) or set(body) - AB_PREPARE_KEYS or not {"repo", "a", "b", "split"} <= set(body):
            raise WiringError(400, "invalid request", "The request was not understood.")
        privacy = _privacy(body)
        a, b, split = body["a"], body["b"], body["split"]
        if not all(isinstance(v, str) and lineage._id(v) for v in (a, b)) or split not in loop_gates.AB_SPLITS:
            raise WiringError(400, "invalid request", "An A/B names two version ids and the check or unseen items.")
        repo = self._repo(body["repo"])
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        store, active_commit, active_id = self._record_active(repo.id)
        problem, plan = self._ab_problem(repo, store, a, b, split)
        if problem is not None:
            raise WiringError(409, problem[0], problem[1])
        with self._mu:
            looks = dict(self.looks.get(f"{repo.id}:{plan['pin_hash']}") or {s: 0 for s in loops.SPLITS})
        if split == "holdout":  # 5.2 DF-A: the unseen count as every gate reads it (never below the record)
            looks["holdout"] = self._holdout_looks(repo.id, plan["pin_hash"])
        summary = ab_summary(repo=repo, privacy=privacy, a=a, b=b, plan=plan, active_commit=active_commit,
                             looks=int(looks.get(split, 0)))
        if active_commit == UNKNOWN_ACTIVE or not ab_summary_bound(summary, a, b, split, active_commit):
            raise WiringError(500, "summary refused", "The summary was not built right. Nothing was started.")
        prepare_id = str(uuid.uuid4())
        with self._mu:  # 5.2 FX1 (S-L2, E-L2): purge, cap check, nonce and insert under one hold (hello_gate.prepare)
            self._purge()
            if len(self._ab_pending) >= L.MAX_PENDING:
                raise WiringError(503, "too many pending", "Too many A/B comparisons are waiting for Hello.")
            nonce = self.l.presence.issue(AB_PURPOSE, prepare_id)
            if not isinstance(nonce, str) or not L.NONCE_RX.fullmatch(nonce):
                raise WiringError(503, "too many pending",
                                  "Too many A/B comparisons are waiting for Hello. Try again later.")
            self._ab_pending[prepare_id] = PendingAB(prepare_id, nonce, summary, self.l.mono(), repo.id, a, b, split,
                                                     active_id, active_commit, plan)
        return {"ok": True, "prepare_id": prepare_id, "nonce": nonce, "summary": summary, "purpose": AB_PURPOSE,
                "expires_in_s": L.PREPARE_TTL_S, "presence": True}

    def ab_commit(self, body) -> dict:
        """POST {prepare_id, nonce, signature}: the A/B starts, once Hello proved it under mc-ab-v1 (the nonce is single
        use and was issued for that purpose and prepare id only). Every check runs again under the repo's lock (the
        active commit as shown, the repo free, the plan as shown); the record's start line is written first."""
        if not isinstance(body, dict) or set(body) != {"prepare_id", "nonce", "signature"} \
                or not isinstance(body["prepare_id"], str) or not L.UUID_RX.fullmatch(body["prepare_id"]) \
                or not isinstance(body["nonce"], str) or not L.NONCE_RX.fullmatch(body["nonce"]) \
                or not isinstance(body["signature"], str) or len(body["signature"]) > 2 * L.MAX_SIGNATURE_BYTES:
            raise WiringError(400, "invalid request", "The request was not understood.")
        if self.l.presence is None or not self.l.presence.available():
            raise WiringError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        with self._mu:
            pending = self._ab_pending.pop(body["prepare_id"], None)  # single use, whatever happens next
        if pending is None:
            raise WiringError(409, "unknown ab", "That A/B was not prepared, or was already used.")
        if not hmac.compare_digest(body["nonce"], pending.nonce):
            self.l.presence.prove(AB_PURPOSE, pending.prepare_id, body["nonce"], None, b"")
            raise WiringError(403, "proof refused", "The Windows Hello proof was not accepted.")
        self._proved(AB_PURPOSE, pending.prepare_id, pending.prepare_id, body["nonce"], body["signature"],
                     pending.summary, pending.created_mono)
        if not ab_summary_bound(pending.summary, pending.a, pending.b, pending.split, pending.active_commit):
            raise WiringError(500, "summary refused", "The summary was not built right. Nothing was started.")
        repo = self._repo(pending.repo_id)
        with self._repo_lock(repo.id):
            store, active_commit, active_id = self._record_active(pending.repo_id)
            if store is not None and (pending.active_commit, pending.active_id) != (active_commit, active_id):
                raise WiringError(409, "stale", ACTIVE_MOVED)
            problem, plan = self._ab_problem(repo, store, pending.a, pending.b, pending.split)
            if problem is not None:
                raise WiringError(409, problem[0], problem[1])
            if plan != pending.plan:
                raise WiringError(409, "stale", "The A/B's pin, noise or cost changed since the summary was shown. "
                                                "Nothing was started: prepare it again.")
            ab_id = uuid.uuid4().hex[:16]
            self._ab_line(repo.id, {"ab_id": ab_id, "action": "ab_started", "a": pending.a, "b": pending.b,
                                    "split": pending.split, "purpose": AB_PURPOSE,
                                    "numbers": _ab_numbers(plan, "running", 0.0, 0)})
            ab = {"id": ab_id, "repo_id": repo.id, "repo_path": repo.path, "a": pending.a, "b": pending.b,
                  "commits": [pending.a.split(":", 1)[0], pending.b.split(":", 1)[0]], "plan": plan, "spent": 0.0,
                  "looks": 0, "step": 0, "scores": [None, None], "per_item": plan["estimate"] / (2 * plan["items"]),
                  "child": None, "live": None, "ending": None}
            with self._mu:
                self._abs[repo.id] = ab
        self.counts["abs_started"] += 1
        self._save(None)
        return {"ok": True, "repo": repo.id, "ab_id": ab_id, "status": "running"}

    def _ab_line(self, repo_id: str, data: dict) -> None:
        """One A/B line in the repo's lineage, or 503 with nothing changed (the promotion lines' rule)."""
        with self._lineage_mu:
            store = self._lineage_store(repo_id)
            if store is None:
                raise WiringError(409, "no history", NO_HISTORY)
            events = [("ab", self._now(), data)]
            try:
                raw, seq, last = lineage.to_append(store, events)
                self._lineage_append(self._lineage_path(repo_id), raw)
                lineage.advance(store, events, seq, last)
                self._lineage_head(repo_id, store)
            except Exception:  # noqa: BLE001 - nothing starts or ends without its line
                self.counts["lineage_errors"] += 1
                self._mark_incomplete(repo_id)
                self._lineage.pop(self._history_id(repo_id), None)
                logger.warning("loop lineage: an A/B line could not be written; nothing was changed")
                raise WiringError(503, "history write failed", "The loop's history could not be written, so nothing "
                                                               "was changed. Try again.") from None

    def _ab_dir(self, repo_id: str) -> Path:
        return self.l.folder / LOOPS_DIR / AB_DIR.format(stem=lineage.file_stem(repo_id))

    def _tick_abs(self) -> None:
        with self._mu:
            running = list(self._abs.items())
        for repo_id, ab in running:
            with self._repo_lock(repo_id):
                with self._mu:
                    if self._abs.get(repo_id) is not ab:
                        continue
                try:
                    self._tick_ab(repo_id, ab)
                except Exception:  # noqa: BLE001 - an A/B that breaks ends as failed; nothing else changes
                    logger.warning("loop A/B: a step failed; the A/B ends")
                    with self._mu:
                        gone = self._abs.get(repo_id) is not ab  # D5 review 6: it ended inside the step after all
                    if not gone:  # an end already waiting to be written keeps its own numbers (an answer, maybe)
                        pending = ab["ending"]
                        self._end_ab(repo_id, ab, pending["verdict"] if pending else "failed", pending)

    def _tick_ab(self, repo_id: str, ab: dict) -> None:
        """One step: a running eval checked against the wall and the cap (on its running cost or the time estimate, as
        a shadow's: D3 fix round 1); a finished one read; then the next version's eval, or the answer."""
        if ab["ending"] is not None:  # its end line could not be written yet: tried again
            self._end_ab(repo_id, ab, ab["ending"]["verdict"], ab["ending"])
            return
        plan = ab["plan"]
        child = ab["child"]
        if child is not None:
            live = ab["live"]
            if not self._exited(child, live):
                if child.get("killed"):
                    return
                so_far = self._shadow_running_cost(ab, child)  # (the same honest running cost as a shadow's)
                if self.l.mono() - child["started_mono"] >= self.l.settings().wall_s:
                    child["killed"] = "limit"
                elif ab["spent"] + so_far >= plan["cost_cap"]:
                    child["killed"], child["charge"] = "cap", so_far  # stopped at the cap, not after it
                if child.get("killed") and live is not None:
                    self.l.jobs.terminate(live.job)
                return
            code = live.process.poll() if live is not None and live.process is not None else None
            scores, cost = self._read_ab_eval(ab, child, code)
            self._cleanup_ab_child(ab)
            ab["spent"] += cost if cost is not None else (child.get("charge") or ab["per_item"] * plan["items"])
            self._ab_keep(repo_id, ab)
            if child.get("killed") == "cap" or ab["spent"] > plan["cost_cap"]:
                self._end_ab(repo_id, ab, "over_cap")
                return
            if scores is None:
                self._end_ab(repo_id, ab, "failed")
                return
            ab["scores"][ab["step"]] = scores
            ab["step"] += 1
        if ab["step"] >= 2:
            try:
                answer = loop_gates.ab_judgement(ab["scores"][0], ab["scores"][1], sigma_run=plan["sigma_run"],
                                                 dev_items=plan["dev_items"], margin=plan["margin"],
                                                 direction=plan["direction"], repeats=loop_gates.AB_REPEATS)
            except loops.LoopError:
                self._end_ab(repo_id, ab, "failed")
                return
            self._end_ab(repo_id, ab, answer["label"], answer=answer)
            return
        if ab["step"] == 1 and 2 * ab["spent"] > plan["cost_cap"]:  # the second eval would cost about the first's
            self._end_ab(repo_id, ab, "over_cap")
            return
        if not self._reserve_side():
            return  # a run slot frees up later
        try:
            self._spawn_ab_eval(repo_id, ab)
        finally:
            self._release_side()

    def _spawn_ab_eval(self, repo_id: str, ab: dict) -> None:
        """One A/B eval: the frozen grader exported at the repo's pin (its hash checked), the version's harness/ at its
        commit, `--split dev|holdout --repeat 1`, in an anonymous kill-on-close job (lost at a restart, which ends the
        A/B as failed). It counts one look at its split when it starts (D3's look accounting, per repo and pin)."""
        plan = ab["plan"]
        folder = self._ab_dir(repo_id)
        self.l.ensure_folder()
        (self.l.folder / LOOPS_DIR).mkdir(exist_ok=True)
        loops.remove_tree(folder)
        folder.mkdir()
        for sub in ("exports", "work", "out", "temp"):
            (folder / sub).mkdir()
        repo, git = Path(ab["repo_path"]), self.loop_git
        cli = self.l.cli()
        if cli is None or self.python is None:
            raise WiringError(503, "no cli", "The Claude CLI was not found.")
        launch_id = str(uuid.uuid4())
        exports = folder / "exports"
        grader = loops.export_grader(git, repo, plan["pin"], exports, expect_hash=plan["pin_hash"])
        harness = loops.export_harness(git, repo, ab["commits"][ab["step"]], exports)
        data = exports / "data"
        saved_jobs.export_tree(self.l.git, repo, plan["pin"], ("data/train", "data/dev"), data)
        out_path = folder / "out" / f"{launch_id}.json"
        argv = [self.python, "-I", str(grader.root / "immutable" / "eval.py"), "--harness", str(harness.harness),
                "--split", plan["split"], "--out", str(out_path), "--repeat", str(loop_gates.AB_REPEATS),
                "--data", str(data / "data"), "--cli", str(cli[0])]
        env = model_env(os.environ if self.l.env is None else self.l.env, folder / "temp", None)
        env.update(self.child_env_extra)
        jobs = self.l.jobs
        if self.l._breakaway is None:
            self.l._breakaway = jobs.breakaway()
        job = jobs.create(job_name(launch_id), named=False)
        with self._mu:  # every scoring is a look, counted as it starts (the unseen items' count is D3's, per pin)
            looks = self.looks.setdefault(f"{repo_id}:{plan['pin_hash']}", {s: 0 for s in loops.SPLITS})
            looks[plan["split"]] = min(lr.MAX_LOOKS, looks[plan["split"]] + loop_gates.AB_REPEATS)
        ab["looks"] += loop_gates.AB_REPEATS
        self._ab_keep(repo_id, ab)
        try:
            jobs.kill_on_close(job)
            with open(folder / f"{launch_id}.out", "xb") as out:
                spawned = jobs.spawn(argv, cwd=str(folder / "work"), env=env, stdout=out, job=job,
                                     flags=self.l._breakaway.flag)
        except BaseException:
            jobs.terminate(job)
            jobs.close(job)
            raise
        stdin = getattr(spawned.process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except OSError:
                pass
        ab["live"] = Live(job, spawned.process)
        ab["child"] = {"launch_id": launch_id, "pid": spawned.pid, "created": spawned.created, "out": str(out_path),
                       "started_mono": float(self.l.mono()), "killed": None}
        self.counts["ab_evals"] += 1
        self._save(None)  # the look count with the state

    def _read_ab_eval(self, ab: dict, child: dict, code) -> tuple[dict | None, float | None]:
        """(item -> score, the eval's cost) of a finished A/B eval, or (None, its partial cost)."""
        plan = ab["plan"]
        out = Path(child["out"])
        if code == 0 and not child.get("killed") and out.is_file() and out.stat().st_size <= MAX_EVAL_OUT:
            try:
                with open(out, "rb") as handle:
                    raw = handle.read(MAX_EVAL_OUT + 1)
                file = loops.read_eval_file(raw, split=plan["split"], primary=plan["primary"],
                                            runs=loop_gates.AB_REPEATS, items=plan["items"])
                if file.dataset is not None:  # 5.2 D6: its looks (counted at its start) are the new version's, if new
                    own = loop_gates.AB_REPEATS if plan["split"] == "holdout" else 0
                    self._dataset_seen(ab["repo_id"], plan["pin_hash"], file.dataset, own, None)
                return file.item_averages(), float(file.cost_usd)
            except (OSError, loops.LoopError):
                pass
        return None, partial_cost(out)

    def _cleanup_ab_child(self, ab: dict) -> None:
        live, ab["live"], ab["child"] = ab["live"], None, None
        if live is not None:
            try:
                self.l.jobs.terminate(live.job)
                self.l.jobs.close(live.job)
            except Exception:  # noqa: BLE001
                pass
        loops.remove_tree(self._ab_dir(ab["repo_id"]))

    def _end_ab(self, repo_id: str, ab: dict, verdict: str, numbers: dict | None = None, answer=None) -> None:
        """The A/B's end line (its answer, or why it has none), written to the record. A line that can't be written is
        tried again on the next tick (the record still says it runs, so nothing else starts on the repo meanwhile)."""
        self._cleanup_ab_child(ab)
        if numbers is None:
            numbers = _ab_numbers(ab["plan"], verdict, ab["spent"], ab["looks"], answer, ab["scores"])
        try:
            self._ab_line(repo_id, {"ab_id": ab["id"], "action": "ab_ended", "a": ab["a"], "b": ab["b"],
                                    "split": ab["plan"]["split"], "purpose": None, "numbers": numbers})
        except WiringError:
            ab["ending"] = numbers
            return
        with self._mu:
            if self._abs.get(repo_id) is ab:
                del self._abs[repo_id]
            if (self.ab_progress.get(repo_id) or {}).get("ab_id") == ab["id"]:
                del self.ab_progress[repo_id]
        self.counts["abs_ended"] += 1
        self._save(None)
        self._record_worn(repo_id, ab["plan"].get("pin_hash"))  # 5.2 D6: its looks may have worn the unseen items (no run saves meanwhile)

    def _ab_keep(self, repo_id: str, ab: dict) -> None:
        """Fix round L2: the running A/B's spend and looks into the state file now (write-ahead of the next step)."""
        with self._mu:
            self.ab_progress[repo_id] = {"ab_id": ab["id"], "spent": round(float(ab["spent"]), 6),
                                         "looks": int(ab["looks"])}
        self._save(None)

    def _end_leftover_abs(self, only: str | None = None) -> None:
        """At the collector's start (every repo) or a stop (`only` that repo): an A/B the record says runs with none in
        memory lost its eval with the last collector (kill-on-close), so it ends as failed. Each repo under its lock.
        5.2 DF-A (review 2): never while the state file is unreadable (its kept progress is unknown: the A/B stays
        recorded, which blocks the repo anyway); and with no kept progress for it, its unseen looks are the most it
        could have taken (both scorings), never 0, so the record never says fewer looks than were taken."""
        if getattr(self.l, "state_unreadable", False):
            return
        for repo in self.l.settings().repos:
            if only is not None and repo.id != only:
                continue
            with self._repo_lock(repo.id):
                with self._mu:
                    if repo.id in self._abs:
                        continue
                with self._lineage_mu:
                    store = self._lineage_store(repo.id) if lineage.file_stem(repo.id) else None
                    running = store.ab if store is not None else None
                    started = json.loads(json.dumps(store.ab_results.get(running))) if running is not None else None
                if started is None:
                    continue
                numbers = {**started["numbers"], "verdict": "failed"}
                with self._mu:
                    kept = self.ab_progress.get(repo.id)
                if kept is not None and kept["ab_id"] == running:  # L2: what it really spent and looked at
                    numbers.update(spent_usd=kept["spent"], looks=kept["looks"])
                elif started["split"] == "holdout":  # 5.2 DF-A (review 2): unknown: the worst case
                    numbers.update(looks=2 * loop_gates.AB_REPEATS)
                try:
                    self._ab_line(repo.id, {"ab_id": running, "action": "ab_ended", "a": started["a"],
                                            "b": started["b"], "split": started["split"], "purpose": None,
                                            "numbers": numbers})
                except WiringError:
                    continue
                with self._mu:
                    if (self.ab_progress.get(repo.id) or {}).get("ab_id") == running:
                        del self.ab_progress[repo.id]
                loops.remove_tree(self._ab_dir(repo.id))

    def ab_stop(self, body) -> dict:
        """POST {repo}: end the repo's A/B early (no Hello: nothing changes in any loop; what it spent stays spent). App-key
        only, the safe direction (AS: accepted as app-key only, plan §13)."""
        if not isinstance(body, dict) or set(body) != {"repo"} or not isinstance(body["repo"], str) \
                or not agents_hash(body["repo"]):
            raise WiringError(400, "invalid request", "The request was not understood.")
        repo_id = body["repo"]
        with self._repo_lock(repo_id):
            with self._mu:
                ab = self._abs.get(repo_id)
            if ab is None:
                if self._recorded_ab(repo_id) is None:
                    raise WiringError(409, "no ab", "No A/B comparison is running on this repository.")
                self._end_leftover_abs(only=repo_id)
                if self._recorded_ab(repo_id) is not None:
                    raise WiringError(503, "history write failed", "The loop's history could not be written, so the "
                                                                   "A/B is still recorded. Try again.")
                return {"ok": True, "repo": repo_id, "status": "ended_early"}
            if ab["ending"] is not None:  # its end (an answer, maybe) is not recorded yet: kept, not replaced
                raise WiringError(503, "history write failed", "The A/B's end could not be written yet, so nothing is "
                                                               "recorded. Try again.")
            self._end_ab(repo_id, ab, "ended_early")
            if ab["ending"] is not None:  # D5 review 5: its end line could not be written; the next tick tries again
                raise WiringError(503, "history write failed", "The A/B's end could not be written yet; it is tried "
                                                               "again shortly. Nothing more is spent.")
        return {"ok": True, "repo": repo_id, "status": "ended_early"}

    def ab_view(self, repo_id, store: "lineage.Store", direction: str = "max") -> dict:
        """(no lock held) What the loop page shows for A/B: the versions it may compare (the newest in the record, by
        number), the splits, the cap, the running one with its progress and the newest answers, each in the fixed
        "better / worse / within noise" words with its numbers. Numbers, ids and fixed labels only, at every level."""
        with self._lineage_mu:
            record = lineage.ab_view(store, MAX_AB_VIEW)
            entries = sorted(store.entries.values(), key=lambda e: e["created_seq"], reverse=True)
            numbers = {e["id"]: self._number_of(e) for e in entries}
            options = ab_options(entries, numbers, direction, store.archived_run_starts)
        with self._mu:
            live = dict(self._abs[repo_id]) if repo_id in self._abs else None
        running = None
        if live is not None:
            running = {"ab_id": live["id"], "a": live["a"], "b": live["b"], "split": live["plan"]["split"],
                       "items": live["plan"]["items"], "cost_cap_usd": live["plan"]["cost_cap"],
                       "spent_usd": round(live["spent"], 6), "looks": live["looks"],
                       "step": ("a", "b", "done")[min(int(live["step"]), 2)]}
        results = []
        for row in record["results"]:
            if row["action"] != "ab_ended":
                continue
            n = row["numbers"]
            results.append({"ab_id": row["ab_id"], "a": row["a"], "b": row["b"], "a_number": numbers.get(row["a"]),
                            "b_number": numbers.get(row["b"]), "split": row["split"], "at": row["at"], **n,
                            "words": ab_words(numbers.get(row["a"]), numbers.get(row["b"]), n)})
        return {"options": options, "splits": list(loop_gates.AB_SPLITS), "cost_cap_usd": loop_gates.AB_COST_CAP_USD,
                "running": running, "recorded_running": record["running"], "results": results}

# --- module helpers ---------------------------------------------------------------------------------------------------------------
AB_OUTCOMES = ("live", "approved", "rejected", "crashed", "scored")  # 5.2 LX: an A/B option's fixed outcome word


def _when(a: Mapping) -> float | None:
    """An appearance's proposed time as a number (None: not recorded)."""
    t = a.get("proposed_at")
    return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else None


def ab_outcome(entry: Mapping) -> str:
    """5.2 LX: one fixed word for what a version was: live (the active one), approved (approved, in a shadow, or once
    active), rejected, crashed (rejected because it crashed in some run) or scored (only tried: a candidate, or a start
    version that was never approved)."""
    state = entry.get("state")
    if state == "active":
        return "live"
    if state in ("approved", "shadow") or (state == "retired" and entry.get("was_active") is True):
        return "approved"
    if state == "rejected":
        crashed = any(a.get("status") == "crashed" for a in entry.get("appearances") or [])
        return "crashed" if crashed else "rejected"
    return "scored"


def _run_order(entries, archived: Mapping | None = None) -> tuple[dict, dict]:
    """5.2 LX: each recorded run's start (its first proposed version; inf when none of its times is recorded) and its
    ordinal (1 = the oldest start, ties by run id; the untimed runs after the timed ones).
    5.2 FX1 (D9 E-M2): `archived` (the store's archived_run_starts) counts the runs whose versions were archived too,
    so a compaction never shifts a number; the runs folded into its count come before any run that started after them.
    Only runs with an entry in `entries` get an ordinal."""
    archived = archived or {}
    starts: dict[str, float] = {rid: float("inf") if t is None else float(t)
                                for rid, t in (archived.get("runs") or {}).items()}
    folded, until = int(archived.get("folded") or 0), archived.get("until")
    live: set[str] = set()
    for e in entries:
        for a in e.get("appearances") or []:
            rid, t = a.get("run_id"), _when(a)
            if not isinstance(rid, str) or rid == lineage.NOT_RECORDED:
                continue
            starts[rid] = min(starts.get(rid, float("inf")), t if t is not None else float("inf"))
            live.add(rid)
    order = sorted(starts, key=lambda r: (starts[r], r))
    ordinal = {rid: i + 1 + (folded if until is not None and starts[rid] > until else 0) for i, rid in enumerate(order)}
    return {r: starts[r] for r in live}, {r: ordinal[r] for r in live}


def timed_run_ordinals(entries, archived: Mapping | None = None) -> dict[str, int]:
    """5.2 SF2: the lineage answer's run ordinals, by the A/B pickers' rule (_run_order, over the whole record, so a cut
    answer numbers runs as the pickers do): a timed run keeps its picker number; a run with no recorded time gets none
    (as the page's runOrdinals: its number would say nothing about when it ran)."""
    starts, ordinal = _run_order(entries, archived)
    return {rid: n for rid, n in ordinal.items() if starts[rid] != float("inf")}


def ab_options(entries: list, numbers: Mapping, direction: str = "max",
               archived: Mapping | None = None) -> list[dict]:
    """5.2 LX: the A/B pickers' options (newest first, at most MAX_AB_OPTIONS): per version its id, number and state as
    before, plus the run its number comes from (1 = the record's oldest run, by when that run's first version was
    proposed), that run's start time, the version's best known check score in that run (the highest, or the lowest on a
    "min" loop: the loop's own direction) and its fixed outcome word. Numbers and
    fixed words only (never a run id, a path or text a run wrote). `entries` are sorted newest first. `archived`: the
    store's archived_run_starts (FX1: archived runs still count, so a compaction shifts no number)."""
    starts, ordinal = _run_order(entries, archived)
    out: list[dict] = []
    for e in entries:
        number = numbers.get(e["id"])
        if number is None:
            continue
        apps = e.get("appearances") or []
        mine = sorted((a for a in apps if a.get("number") == number and a.get("run_id") in ordinal),
                      key=lambda a: ordinal[a["run_id"]])
        rid = mine[0]["run_id"] if mine else None
        in_run = [a for a in apps if a.get("run_id") == rid] if rid is not None else apps  # its scores in that run
        checks = [float(s["dev"]) for a in in_run if isinstance(s := a.get("scores"), Mapping)
                  and isinstance(s.get("dev"), (int, float)) and not isinstance(s.get("dev"), bool)]
        best = (min if direction == "min" else max)(checks) if checks else None
        started = starts.get(rid) if rid is not None else None
        out.append({"id": e["id"], "number": number, "state": e["state"],
                    "run": ordinal[rid] if rid is not None else None,
                    "run_started": started if started is not None and started != float("inf") else None,
                    "check": round(best, 6) if best is not None else None, "outcome": ab_outcome(e)})
        if len(out) >= MAX_AB_OPTIONS:
            break
    return out


def parse_cat_batch(out: bytes, count: int, contents: bool) -> list | None:
    """`git cat-file --batch` (contents) or `--batch-check` answers for `count` names: per name (oid, type, data) or None
    (missing or ambiguous); None for the whole answer when it has another shape."""
    items: list = []
    pos = 0
    for _ in range(count):
        end = out.find(b"\n", pos)
        if end < 0:
            return None
        head = out[pos:end].decode("ascii", "replace").split(" ")
        pos = end + 1
        if len(head) == 3 and head[2].isdigit():
            data = b""
            if contents:
                size = int(head[2])
                data = out[pos:pos + size]
                if len(data) != size or out[pos + size:pos + size + 1] != b"\n":
                    return None
                pos += size + 1
            items.append((head[0], head[1], data))
        elif len(head) == 2 and head[1] in ("missing", "ambiguous"):
            items.append(None)
        else:
            return None
    return items if pos == len(out) else None


def parse_tree_object(data: bytes, oid_bytes: int) -> list[tuple[str, str, str]] | None:
    """A raw git tree object (`mode SP name NUL <oid bytes>` per entry) as (mode, name, hex oid); None when it has another
    shape or a name that is not UTF-8 or holds a slash."""
    if oid_bytes not in (20, 32):
        return None
    out, pos = [], 0
    while pos < len(data):
        space = data.find(b" ", pos)
        nul = data.find(b"\0", space + 1) if space >= 0 else -1
        if space < 0 or nul < 0 or nul + 1 + oid_bytes > len(data):
            return None
        try:
            mode, name = data[pos:space].decode("ascii"), data[space + 1:nul].decode("utf-8")
        except UnicodeDecodeError:
            return None
        if not name or "/" in name or not mode.isdigit():
            return None
        out.append((mode, name, data[nul + 1:nul + 1 + oid_bytes].hex()))
        pos = nul + 1 + oid_bytes
    return out


def agents_hash(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"h:[0-9a-f]{16}", value) is not None


MAX_ALIASES = 8  # 5.2 DF-A: other ids kept per repo (one per salt reset; the oldest beyond this go)
MAX_ALIAS_REPOS = 500


def _linked_ids(member: str, ids) -> list[str]:
    """5.2 DF-A fix round (M2): `member`'s linked ids, oldest first, without itself or repeats. Past MAX_ALIASES the
    first (the repo's original id, whose file holds the history) is always kept, then the newest."""
    out = [i for i in dict.fromkeys(ids) if i != member and agents_hash(i)]
    return out if len(out) <= MAX_ALIASES else [out[0], *out[-(MAX_ALIASES - 1):]]


def _look_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _clamped_look(value, split: str) -> int:
    """5.2 DF-A (security 1): one saved look count as loaded. A number is clamped into 0..MAX_LOOKS; anything else is
    unreadable, which for the unseen split counts as the cap reached (fail closed: a damaged count never reads as 0
    looks) and for the other splits as 0 (they gate nothing)."""
    if split == "holdout" and _look_number(value) and value < 0:  # (fix round nit: damage, so it fails closed)
        return lr.MAX_LOOKS
    if _look_number(value):  # (fix round nit: the unseen count rounds up, never down)
        return max(0, min(lr.MAX_LOOKS, math.ceil(value) if split == "holdout" else int(value)))
    return lr.MAX_LOOKS if split == "holdout" else 0


def schema_bind_ok(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}:card[0-9]{1,7}", value) is not None and len(value) <= 128


def _version_ok(v) -> bool:
    return isinstance(v, dict) and type(v.get("number")) is int and 1 <= v["number"] <= lr.MAX_VERSION \
        and isinstance(v.get("commit"), str) and loops.COMMIT_RX.fullmatch(v["commit"]) is not None \
        and isinstance(v.get("tree_hash"), str) and re.fullmatch(r"[0-9a-f]{64}", v["tree_hash"]) is not None


def _privacy(body: Mapping) -> str:
    privacy = body.get("privacy", "full")
    if privacy not in L.PRIVACY_LEVELS:
        raise WiringError(400, "invalid request", "privacy is off, semi or full.")
    return privacy


STATE_MAX_BYTES = 4 * 1024 * 1024  # the launcher's own limit for its state file (Launcher._load_state)
# 5.2 DF-A (nit 14): a launch setting the runner's own range checks refuse (its developer text never reaches the page)
OUT_OF_RANGE = "That launch setting is out of range. Nothing was started."
# 5.2 DF-A (security 2b): said in the launch summary when another registered launch repo shares this one's root commit
ALSO_REGISTERED = ("This loop repo is also registered at another path: its looks at the unseen {noun} are counted "
                   "separately.")
# 5.2 DF-A (security 1): the refusal while the state file exists but could not be read
# 5.3 FX1: the line alone is also the Loops page's health line while the file stays unreadable (list_rows' state_note)
STATE_UNREADABLE_LINE = (f"The dashboard's loop state file ({L.STATE_FILE}) could not be read, so no loop can start "
                         "until it is repaired. To repair it, move the file away or delete it, then restart the collector: "
                         "the dashboard then starts a fresh state, and the unseen-look counts are kept in the loop "
                         "history.")  # 5.3 E2b item 9 (FX1 decision): + "then restart the collector"
STATE_UNREADABLE = STATE_UNREADABLE_LINE + " Nothing was started."
# 5.2 DF-A fix round (S2): the repo's history file exists but could not be read (its record of looks is unknown)
HISTORY_UNREADABLE = ("This loop's history file could not be read, so its unseen-look count is unknown and no loop, "
                      "shadow test or unseen A/B can start until it is repaired. Nothing was started.")


def _unseen_room_or_refuse(looks: int, runs: int, cap: int, what: str = "a launch (its setup and one try)",
                           noun: str | None = None) -> None:
    """5.2 FX1: a launch (its setup scores the start version R times on the unseen items, and one try's pick R more) or an
    A/B on them is refused when those looks would pass the pin's hard cap (loop_gates.unseen_room), checked before Hello
    and again at the commit. The words say "used up" only when no look is left (fix round E2, as the board's used_up),
    else how many are left and what `what` needs."""
    if not loop_gates.unseen_room(looks, runs, cap):
        raise WiringError(409, "unseen used up", f"{loop_gates.unseen_words(looks, cap, f'{what} needs {runs}', noun)}. "
                                                 "Nothing was started.")


# 5.2 BR: the stored unseen scores (LoopWiring.unseen_scores). One entry per exact key; at most this many are kept (the
# oldest stored go first). The seal's prefix keeps it apart from every other value the collector hashes.
MAX_UNSEEN_SCORES = 200
UNSEEN_SEAL = "loop-unseen-scores:"
UNSEEN_KEY_FIELDS = ("repo", "pin_hash", "dataset", "segment", "tree_hash", "repeats", "eval_model", "grader_model")
# Fix round 1: the store's size budget in canonical JSON (the oldest go first past it), so the launcher's state file
# stays well under its STATE_MAX_BYTES load limit with every other part it keeps.
UNSEEN_STORE_BYTES = 1024 * 1024
UNSEEN_ENTRY_FIELDS = ("key", "run_id", "version", "score", "items", "passes", "stats", "at", "seal")
REUSE_WORDS = "Start version already scored under this grader pin: no setup looks needed"
LAUNCH_WHAT = "a launch (its setup and one try)"  # (FX1's words: what a launch needs room for)
REUSE_WHAT = "a launch (one try; its setup reuses stored scores)"
REUSE_GONE = ("The summary said this launch would reuse stored unseen scores, but they have changed or are gone. "
              "Nothing was started: prepare the launch again.")


def _run_words(number: int | None) -> str:
    """5.2 BR: the source run in words: "run 3", or "an earlier run" when its page number is not known."""
    return f"run {int(number)}" if number is not None else "an earlier run"


def unseen_key(repo_id: str, pin_hash: str, dataset: str | None, tree_hash: str, repeats: int, eval_model: str,
               grader_model: str, segment: int | None = None) -> dict:
    """5.2 BR: what a stored unseen scoring is keyed by: the repo and its grader pin hash, the pin's D6 dataset version
    (the record's salted hash; None: no eval reported one), the version's harness tree hash, R and the eval model (the
    loop.json's, and the one the launch named). Every part must match for a reuse."""
    return {"repo": repo_id, "pin_hash": pin_hash, "dataset": dataset, "segment": segment, "tree_hash": tree_hash,
            "repeats": int(repeats), "eval_model": eval_model, "grader_model": grader_model}


def unseen_key_id(key: Mapping) -> str:
    """The key's id (the store's index): a sha256 of its canonical JSON."""
    return hashlib.sha256(json.dumps(dict(key), sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _unseen_bytes(store: Mapping) -> int:
    """5.2 BR fix round 1: the store's size as the state file writes it (canonical JSON)."""
    return len(json.dumps(store, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _trim_unseen(store: dict) -> int:
    """5.2 BR fix round 1: drop the oldest entries (insertion order: newest last) until the store fits its size budget;
    how many went."""
    dropped = 0
    while store and _unseen_bytes(store) > UNSEEN_STORE_BYTES:
        store.pop(next(iter(store)))
        dropped += 1
    return dropped


def _same_scores(old: Mapping, new: Mapping) -> bool:
    """5.2 BR fix round 6: the same scoring stored again (a replayed delivery): every field but when and the seal."""
    return all(old.get(k) == new.get(k) for k in UNSEEN_ENTRY_FIELDS if k not in ("at", "seal"))


def _unseen_shape_ok(entry) -> bool:
    """A stored entry's exact shape: the key's parts, the source run and version, the R-run mean score, the per-item
    means and first-run passes on the same items, the unseen stats (or None), when it was stored and its seal."""
    if not isinstance(entry, dict) or set(entry) != set(UNSEEN_ENTRY_FIELDS):
        return False
    key = entry["key"]
    sha = lambda v: isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) is not None  # noqa: E731
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)  # noqa: E731
    if not isinstance(key, dict) or set(key) != set(UNSEEN_KEY_FIELDS) or not agents_hash(key["repo"]) \
            or not sha(key["pin_hash"]) or not (key["dataset"] is None or sha(key["dataset"])) \
            or not (key["segment"] is None if key["dataset"] is None
                    else type(key["segment"]) is int and 1 <= key["segment"] <= 10 ** 6) \
            or not sha(key["tree_hash"]) or type(key["repeats"]) is not int \
            or not 1 <= key["repeats"] <= loop_gates.MAX_REPEATS \
            or not isinstance(key["eval_model"], str) or key["eval_model"] not in loops.LOOP_MODELS \
            or not isinstance(key["grader_model"], str) or key["grader_model"] not in loops.LOOP_MODELS:
        return False
    items, passes = entry["items"], entry["passes"]
    if not isinstance(entry["run_id"], str) or not lr.RUN_ID_RX.fullmatch(entry["run_id"]) \
            or type(entry["version"]) is not int or not 1 <= entry["version"] <= lr.MAX_VERSION \
            or not num(entry["score"]) or not num(entry["at"]) or not isinstance(entry["seal"], str) \
            or not isinstance(items, dict) or not 1 <= len(items) <= lr.MAX_ITEMS \
            or not all(sha(k) and num(v) for k, v in items.items()) \
            or not isinstance(passes, dict) or set(passes) != set(items) \
            or not all(type(v) is bool for v in passes.values()):
        return False
    try:
        lr._conform(entry["stats"], lr._opt(lr.SPLIT_STATS), "stats")
    except lr.RunnerError:
        return False
    return True


def _nodes(value) -> int:
    """The JSON items in `value` as api._loop_json counts them against its budget (every value, keys not counted)."""
    if isinstance(value, dict):
        return 1 + sum(_nodes(v) for v in value.values())
    if isinstance(value, list):
        return 1 + sum(_nodes(v) for v in value)
    return 1


def _head_ok(repo_id, head) -> bool:
    """A lineage head as the state file keeps it (fix round 2)."""
    return agents_hash(repo_id) and isinstance(head, dict) and set(head) == {"seq", "last_hash", "max_number"} \
        and type(head["seq"]) is int and 0 <= head["seq"] <= 10 ** 9 and isinstance(head["last_hash"], str) \
        and re.fullmatch(r"[0-9a-f]{64}", head["last_hash"]) is not None and type(head["max_number"]) is int \
        and 0 <= head["max_number"] <= lineage.MAX_NUMBER


def _fit(items: list, budget: int, node_budget: int | None = None) -> list:
    """The first items whose JSON fits in `budget` bytes and (D1 review 10) `node_budget` items (at least one, when
    there is one)."""
    out, used, nodes = [], 0, 0
    for item in items:
        size = len(json.dumps(item, separators=(",", ":"))) + 1
        count = _nodes(item) if node_budget is not None else 0
        if out and (used + size > budget or (node_budget is not None and nodes + count > node_budget)):
            break
        out.append(item)
        used += size
        nodes += count
    return out


def _read_private(path: Path, limit: int, check=None) -> bytes | None:
    """5.2 D1: a small private regular file's bytes (None: it does not exist). Refuses (OSError, winsec's errors) a
    link, anything but a regular file, a file over `limit` (checked before and after the capped read) or one that is
    not private, as the launcher reads its state file."""
    if not os.path.lexists(path):
        return None
    if os.path.islink(path) or _is_link(path) or not os.path.isfile(path) or os.path.getsize(path) > limit:
        raise OSError("not a small regular file")
    (check or winsec.check_private)(path)
    with open(path, "rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise OSError("it grew past its limit")
    return raw


def saved_run_repos(path: Path, *, check=None) -> dict | None:
    """wi-q: {loop run id: the loop repo's folder (meta repo_path, exactly what _project_label hashes)} of the runs saved
    in the launcher's state file (`loops.runs`), for the collector's loop work-folder fold. Read with the launcher's own
    rules (a small regular file, not a link, private by winsec.check_private, as Launcher._load_state and
    launcher.load_settings), and strictly but lightly: a run counts only when its run id is a UUID, its repo_path a
    string, its repo_id a hash and its runner and children objects (_run_from's cheap checks; no LoopRun is built).
    {} when the file is absent or holds no loops; None when it could not be read, is over the limit (checked before and
    after the capped read, as agents_settings._read) or is not a JSON object (the caller keeps what it had). The paths
    stay in the caller's memory: never stored or logged."""
    try:
        if not os.path.lexists(path):
            return {}
        if not os.path.isfile(path) or os.path.islink(path) or os.path.getsize(path) > STATE_MAX_BYTES:
            return None
        (check or winsec.check_private)(path)
        with open(path, "rb") as handle:
            raw = handle.read(STATE_MAX_BYTES + 1)
        if len(raw) > STATE_MAX_BYTES:  # second review R-Q-3: it grew after the size check
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
        return None
    if not isinstance(doc, dict):
        return None
    part = doc.get("loops")
    if not isinstance(part, dict) or part.get("format") != STATE_FORMAT or not isinstance(part.get("runs"), list):
        return {}
    found = {}
    for item in part["runs"]:
        run_id = item.get("run_id") if isinstance(item, dict) else None
        if isinstance(run_id, str) and L.UUID_RX.fullmatch(run_id) and isinstance(item.get("repo_path"), str) \
                and agents_hash(item.get("repo_id")) and isinstance(item.get("runner"), dict) \
                and isinstance(item.get("children"), dict):
            found[run_id] = item["repo_path"]
    return found


def _run_from(item) -> LoopRun | None:
    """One saved loop run, strictly: its meta keys, its children and the runner's own strict loader."""
    if not isinstance(item, dict) or not isinstance(item.get("runner"), dict) or not isinstance(item.get("children"), dict):
        return None
    meta = {k: v for k, v in item.items() if k not in ("runner", "children")}
    if set(meta) - META_KEYS or not isinstance(meta.get("run_id"), str) or not L.UUID_RX.fullmatch(meta["run_id"]) \
            or not agents_hash(meta.get("repo_id")) or not isinstance(meta.get("repo_path"), str) \
            or not isinstance(meta.get("pin"), str) or not L.COMMIT_RX.fullmatch(meta["pin"]) \
            or not isinstance(meta.get("pin_hash"), str) or not re.fullmatch(r"[0-9a-f]{64}", meta["pin_hash"]) \
            or not isinstance(meta.get("models"), dict):
        return None
    if ("start_ref" in meta or "start_commit" in meta) and (
            meta.get("start_ref") != START_REF.format(run_id=meta["run_id"])
            or not isinstance(meta.get("start_commit"), str) or not L.COMMIT_RX.fullmatch(meta["start_commit"])):
        return None  # S5 start-from: both, for this run, or neither
    children = {}
    for key, child in item["children"].items():
        if isinstance(child, dict) and CEILING_KEY not in child:  # 5.2 D4: saved before D4 (no free check)
            child = {**child, CEILING_KEY: None}
        if isinstance(child, dict) and set(child) == CHILD_KEYS | {CEILING_KEY}:  # C2b fix round H1: saved before C2b
            child = {**child, IN_TASK_JOB: None}  # (unknown job)
        if not isinstance(child, dict) or set(child) != CHILD_KEYS | {IN_TASK_JOB, CEILING_KEY} \
                or not (child[CEILING_KEY] is None or (isinstance(child[CEILING_KEY], str) and child.get("role") == "eval"
                                                       and loops.METRIC_RX.fullmatch(child[CEILING_KEY]))) \
                or child.get(IN_TASK_JOB) not in (True, False, None) or child.get("key") != key \
                or not lr.KEY_RX.fullmatch(key) or child.get("status") not in CHILD_STATUSES \
                or child.get("role") not in lr.ROLES or not isinstance(child.get("launch_id"), str) \
                or not L.UUID_RX.fullmatch(child["launch_id"]):
            return None
        children[key] = child
    try:
        runner = lr.LoopRunner.load(item["runner"])
    except lr.RunnerError:
        return None
    if runner.s["run"]["run_id"] != meta["run_id"]:
        return None
    return LoopRun(meta, runner, children, restarted=runner.s["phase"] == "stopped")


def list_item(view: dict, privacy: str = "off") -> dict:
    """One row of GET /api/agents/loops, made only from the run's view model (tools/gen_loop_fixtures.py list_item). S-3:
    the goal (free text) is null at semi and full."""
    now = view["story"]["now"]
    return {"run_id": view["run_id"], "name": view["loop"]["name"],
            "goal": view["loop"]["goal"] if privacy == "off" else None,
            "noun_plural": view["loop"]["noun_plural"], "status": view["status"], "stop_reason": view["stop_reason"],
            "step": now["step"], "iteration": now["iteration"], "iterations": now["iterations"],
            "trying_version": now["trying_version"], "active_version": view["story"]["active"]["version"],
            "pending_version": view["story"]["needs"]["version"], "spent_usd": view["spent_usd"],
            "cost_cap_usd": view["cost_cap_usd"], "turndowns": view["streaks"]["turndowns"],
            "crashes": view["streaks"]["crashes"], "started_at": view["started_at"]}


def snapshot_worktree(git, worktree: str, branch: str, key: str) -> str | None:
    """The proposer's snapshot: its worktree committed on its own branch (no hooks, no fsmonitor, no signing), minus the
    project config a run would load and the copied notes. None when nothing changed (no new version) or on a failure."""
    cwd = Path(worktree)
    head = git(cwd, ["symbolic-ref", "--quiet", "HEAD"])
    if head.code != 0 or head.out.decode("utf-8", "replace").strip() != f"refs/heads/{branch}":
        return None
    before = git(cwd, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"]).out.decode("ascii", "replace").strip()
    # C9 fix round S-2: links are taken as plain files here too (NO_LINKS), as on the worktree add
    if git(cwd, [*L.SNAPSHOT_IDENTITY, *NO_LINKS, "add", "-A", "--", ".", *SNAPSHOT_EXCLUDE]).code != 0:
        return None
    if git(cwd, [*L.SNAPSHOT_IDENTITY, *NO_LINKS, "diff", "--cached", "--quiet"]).code == 0:
        return None  # nothing changed: no new version
    if git(cwd, [*L.SNAPSHOT_IDENTITY, *NO_LINKS, "commit", "-q", "--no-verify", "-m",
                 f"Mission Control loop candidate {key}"]).code != 0:
        return None
    done = git(cwd, ["rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{commit}"])
    text = done.out.decode("ascii", "replace").strip()
    return text if done.code == 0 and L.COMMIT_RX.fullmatch(text) and text != before else None


def check_proposer_argv(argv: list[str], worktree: Path | str) -> None:
    """LOOP_PROPOSER_WRITES on the final argument list: dontAsk, no write rule beyond harness/ (deny beats allow, so the
    write denies of plan 5.3 must be there too), reads allowed ONLY as the worktree's three absolute rules (no bare or
    other read allow), and a command line Windows can hold."""
    allowed = L._section(argv, "--allowedTools")
    denied = set(L._section(argv, "--disallowedTools"))
    writes = {r for r in allowed if r.split("(", 1)[0] in L.WRITE_TOOLS}
    reads = [r for r in allowed if r.split("(", 1)[0] in loops.READ_TOOLS]
    if writes - L.LOOP_PROPOSER_WRITES or argv[argv.index("--permission-mode") + 1] != "dontAsk" \
            or any(r.split("(", 1)[0] in L.COMMAND_TOOLS or r.split("(", 1)[0] in L.LOOP_PROPOSER_REFUSED_TOOLS
                   for r in allowed) \
            or not {f"{t}({s})" for s in loops.PROPOSER_WRITE_DENY_SPECS for t in loops.WRITE_DENY_TOOLS} <= denied:
        raise L.LaunchError(500, "proposer writes", "The proposer's argument list allows more than harness/.")
    if sorted(reads) != sorted(worktree_read_rules(worktree)) \
            or any(r not in L.LOOP_PROPOSER_WRITES and r not in reads for r in allowed):
        raise L.LaunchError(500, "proposer reads", "The proposer's argument list allows reading outside its folder.")
    if len(subprocess.list2cmdline(argv)) > ARGV_MAX_CHARS:
        raise L.LaunchError(500, "argv too long", "The proposer's rules make a command line too long for Windows.")


def launch_summary(*, spec: loops.LoopSpec, run_id: str, repo, privacy: str, start: dict, body: dict, loop_wall_s: int,
                   pin: loops.PinSummary, last_pin: str | None, template, models: dict, start_line: str | None = None,
                   pin_label: str | None = None, unseen_room: Mapping | None = None,
                   reuse_from: str | None = None) -> str:
    """The launch's Hello summary. 5.2 BR: `reuse_from` ("run 3") when the setup reuses the start version's stored
    unseen scores: the setup line, the room line and the cost say so."""
    n, k = int(body["iterations"]), int(body["best_of"])
    # U-14: what it runs, in plain words, first; the technical lines under "Technical:" at the end. U-5: the setup's
    # words, "writer" and "grader" (never "proposer" or "checker"), outside the code names
    if spec.runs_candidate_code:
        plain = f"It runs agent-written code up to {n * k} times."
    else:
        plain = "It runs no agent-written code: the writer model only edits harness/ files, and the grader scores them."
    lines = ["Start an improvement loop (needs Windows Hello)",
             plain,
             # S-3: the goal is free text, shown only at privacy off; the name is a label
             (f"Loop: {spec.goal} ({spec.name}, run {short(run_id)})" if privacy == "off"
              else f"Loop: {spec.name} (run {short(run_id)})"),
             f"Repository: {repo.name} (id {repo.id})" if privacy != "full" else f"Repository: id {repo.id}",
             f"Start version: {start['number']} at commit {start['commit']}",
             *([start_line] if start_line else []),
             f"Tries: {n}, best of {k}; stop after {int(body['plateau'])} versions in a row are rejected by the rules; "
             f"cost cap {_money(float(body['cost_cap_usd']))}; time limit {loop_wall_s / 3600:g} h (Settings)",
             f"Models: writer {models['proposer']}, grader {models['eval']}"]
    repeats = int(body["repeats"])  # 5.2 DR: prepare() has resolved it (the request's, else the loop's default)
    unseen = loops.split_label(spec, "holdout")
    check = f"the {spec.item_noun}-by-{spec.item_noun} check"  # U-13: one name for the paired test
    # C9: the setup is part of what Hello approves (plan §8.3, review L3), so the summary names its K check re-runs
    if reuse_from is None:
        lines.append(f"Setup, first: score version {start['number']} once on the {loops.split_label(spec, 'train')}, "
                     f"{lr.K_RERUNS} times on the {loops.split_label(spec, 'dev')} (to measure the noise) and "
                     f"{_times(repeats)} on the {unseen}")
    else:  # 5.2 BR: its unseen scores from an earlier run under this pin, data and settings stand in
        lines.append(f"Setup, first: score version {start['number']} once on the {loops.split_label(spec, 'train')} "
                     f"and {lr.K_RERUNS} times on the {loops.split_label(spec, 'dev')} (to measure the noise); its "
                     f"score on the {unseen} ({repeats} {'run' if repeats == 1 else 'runs'}) is reused from "
                     f"{reuse_from}")
        lines.append(REUSE_WORDS)
    cost = lr.cost_outline(lr.default_first_estimates(spec), best_of=k, repeats=repeats, reused=reuse_from is not None)
    if repeats > 1:  # RG: R runs per version, x R in the estimate and the cap, before Hello (U-11: "per version")
        start_too = "the starting version's are reused" if reuse_from is not None else "the starting version too"
        lines.append(f"Runs per version: {repeats} on the {unseen} ({start_too}); each {spec.item_noun}'s "
                     f"score is its average, and {check} is added")  # fix round 8: agrees with the reuse line
        if spec.splits["holdout"] < loop_gates.MIN_CHANGED:
            lines.append(f"Warning: only {spec.splits['holdout']} {unseen}, so {check} can never pass "
                         f"(it needs at least {loop_gates.MIN_CHANGED})")
    else:
        lines.append(f"Runs per version: 1 on the {unseen}")
    if unseen_room is not None:
        lines.extend(unseen_room_lines(unseen_room))
    lines.append(f"Cost estimate (list prices): setup about {_money(cost['setup'])}; each try at most about "
                 f"{_money(cost['per_try'])}, of which {_money(cost['unseen'])} is the {unseen} "
                 f"({repeats} x {_money(cost['unseen_one_run'])})")
    lines.append(f"Grader pin: {pin.commit} (grader hash {pin.tree_hash[:16]})" + (f"; {pin_label}" if pin_label else ""))
    if last_pin is not None and pin.changed_since is not None:
        lines.append(f"Grader changed since the last approved pin: {len(pin.changed_since)} files")
        sizes = dict(pin.files)
        lines.extend(f"  {p} ({sizes.get(p, 0)} bytes, {pin.author_date})" for p in pin.changed_since[:150])
    else:
        lines.append(f"Grader: first pin, {len(pin.files)} files")
        lines.extend(f"  {p} ({s} bytes, {pin.author_date})" for p, s in pin.files[:150])
    lines.append("Technical:")
    if spec.runs_candidate_code:
        lines.append(f"Class: any-command. It runs code steered by an agent up to {n * k} times.")
    else:
        lines.append("Class: no commands. The writer only reads and edits harness/; the grader runs the frozen "
                     "grader.")
    lines.append("Model calls: the writer's (the loop-proposer template), and the grader's model_call.py; each "
                 "carries MC_LOOP_RUN.")
    lines.append(f"Templates: {PROPOSER_TEMPLATE} {template.version[:16]}; loop template version {spec.sha256[:16]}")
    lines.append(EXPORT_HONESTY)
    lines.append("Writer rules: dontAsk; allow Read, Glob, Grep in its own folder only, Write(harness/**), "
                 "Edit(harness/**); no commands, web or agents.")
    return "\n".join(L._ascii_line(line, 300) for line in lines)


def unseen_room_lines(room: Mapping) -> list[str]:
    """5.2 FX1 fix round: the launch summary's unseen-look lines (fixed words and numbers). E3: the looks taken under the
    pin and the room left in tries at the run's R (after its setup's own R). S1: the count is keyed by the pin hash (all
    of immutable/ plus loop.json), so a re-pin that left the unseen items alone starts again at 0: said when this pin
    has none and the last pin had some."""
    looks, cap, r = int(room["looks"]), int(room["cap"]), int(room["repeats"])
    reused = bool(room.get("reused"))  # 5.2 BR: the setup reuses the start version's stored scores: it takes none
    noun = room.get("noun") or "items"
    tries = loop_gates.unseen_tries(looks, cap, r, reused)
    # 5.2 DF-A (plain words 2): the agreed line ("runs per version", never "repeats"; a unit on "0 of 6")
    lines = [f"Looks at the unseen {noun}: {looks} of {cap} used under this grader; room for {tries} "
             f"{'try' if tries == 1 else 'tries'} at {r} {'run' if r == 1 else 'runs'} per version."]
    if reused:
        lines.append("The setup reuses the start version's stored unseen scores, so it takes no looks.")
    if looks == 0 and room.get("last_pin_looks"):
        lines.append(f"Looks at the unseen {noun} start again at 0 under this grader "
                     f"({int(room['last_pin_looks'])} used under the last one).")
    if room.get("also_registered"):  # 5.2 DF-A (security 2b): a second path or clone of the same loop repo
        lines.append(ALSO_REGISTERED.format(noun=noun))
    return lines


def looks_line(runner: lr.LoopRunner, card: Mapping, label: str) -> str:
    """C9 (plan §8.2): how often the unseen items have been looked at under this grader pin, each run counted. The count
    is the live one (the caller holds the run's lock): the loop keeps trying while a card waits, so a later try can
    look again after the card was made (second review M1). The card-time count is added when it differs."""
    s = runner.s
    live = int(s["looks"][s["run"]["pin_hash"]]["holdout"] + s["run"]["prior_looks"]["holdout"])
    line = f"Unseen looks: the {label} have been scored {_times(live)} under this grader pin"
    made = int(card["looks"])
    return line if made == live else f"{line} ({_times(made)} when this card was made)"


def answer_results(store: "lineage.Store") -> list[dict]:
    """5.2 D3: each version's last shadow numbers, as the lineage answer serves them (a list: an id is too long for a
    key of the server's re-check; numbers and fixed labels only)."""
    return [{"id": k, **v} for k, v in json.loads(json.dumps(store.shadow_results)).items()]


# --- 5.2 D5: A/B's summary and words ---------------------------------------------------------------------------------------
def ab_fixed_lines(a: str, b: str, split: str, active_commit: str) -> list[str]:
    """The fixed first lines of an A/B summary (the signature covers them): version B's id as the target, the record's
    active commit now, version A's id and the split (in the loop's words: "check items" or "unseen items")."""
    return [*fixed_lines(b, active_commit), f"{AGAINST_LINE}{a}", f"{SPLIT_LINE}{AB_SPLIT_WORDS.get(split, '?')} items"]


def ab_summary_bound(summary: str, a: str, b: str, split: str, active_commit: str) -> bool:
    """Whether `summary` opens with exactly the A/B's fixed lines for these versions, split and active commit."""
    lines = summary.split("\n") if isinstance(summary, str) else []
    return len(lines) > 4 and lines[:4] == ab_fixed_lines(a, b, split, active_commit) and lineage._id(a) \
        and lineage._id(b) and a != b and split in loop_gates.AB_SPLITS \
        and (active_commit in (NO_ACTIVE, UNKNOWN_ACTIVE) or L.COMMIT_RX.fullmatch(active_commit) is not None)


def ab_summary(*, repo, privacy: str, a: str, b: str, plan: Mapping, active_commit: str, looks: int) -> str:
    """What Hello approves for an A/B: the fixed lines, then the versions, the items, the cap, how the answer is given
    and the looks so far (the repo's name below privacy full only; the loop's name, never its goal)."""
    na, nb = plan["numbers"]
    va = f"version {na}" if na is not None else "version A"
    vb = f"version {nb}" if nb is not None else "version B"
    words = AB_SPLIT_WORDS[plan["split"]]
    repo_line = f"Repository: {repo.name} (id {repo.id})" if privacy != "full" else f"Repository: id {repo.id}"
    lines = ab_fixed_lines(a, b, plan["split"], active_commit)
    lines += [f"A/B: {vb} against {va} (needs Windows Hello)",
              f"Items: the same {plan['items']} {words} {plan['noun']} for both, each version scored "
              f"{_times(loop_gates.AB_REPEATS)}; every scoring counts as a look",
              f"Looks so far at the {words} {plan['noun']} under this grader pin: {looks}",
              f"Cost cap: {_money(float(plan['cost_cap']))} (estimate about {_money(float(plan['estimate']))})",
              f"Answer: better, worse or within the noise, by the loop's own noise bar (margin {plan['margin']:.3f})",
              "Nothing in any loop changes: no version goes live and no run starts; you can end it early",
              f"Loop: {plan['loop_name']}", repo_line, f"Grader pin: {plan['pin']}"]
    return "\n".join(L._ascii_line(line, 300) for line in lines)


def _ab_progress_ok(v) -> bool:
    """A saved A/B progress entry (fix round L2): its id, what it spent, its looks."""
    return isinstance(v, dict) and set(v) == {"ab_id", "spent", "looks"} and isinstance(v["ab_id"], str) \
        and re.fullmatch(r"[0-9a-f]{16}", v["ab_id"]) is not None and type(v["spent"]) in (int, float) \
        and 0 <= v["spent"] <= 1e6 and type(v["looks"]) is int and 0 <= v["looks"] <= 2


def _ab_numbers(plan: Mapping, verdict: str, spent: float, looks: int, answer: Mapping | None = None,
                scores=None) -> dict:
    """An A/B line's numbers (lineage.AB_KEYS)."""
    means = [None, None]
    if answer is not None and scores is not None:
        means = [round(sum(s.values()) / len(s), 6) if s else None for s in scores]
    return {"pin_hash": plan["pin_hash"], "items": int(plan["items"]), "cost_cap_usd": float(plan["cost_cap"]),
            "spent_usd": round(float(spent), 6), "looks": int(looks), "verdict": verdict,
            "improvement": None if answer is None else round(answer["improvement"], 6),
            "bar": None if answer is None else round(answer["bar"], 6), "a_mean": means[0], "b_mean": means[1]}


def ab_words(a_number: int | None, b_number: int | None, numbers: Mapping) -> str:
    """An A/B's answer in the loop's fixed words: "better", "worse" or "within the noise" (loop_gates.noise_label's
    labels), with its numbers; or why there is none."""
    va = f"version {a_number}" if a_number is not None else "version A"
    vb = f"Version {b_number}" if b_number is not None else "Version B"
    verdict = numbers["verdict"]
    if verdict in ("better", "worse", "within_noise"):
        imp, bar = numbers["improvement"], numbers["bar"]
        if verdict == "within_noise":
            return f"{vb} is within the noise of {va} ({imp:+.3f}; the bar was {bar:.3f})"
        return f"{vb} is {verdict} than {va} beyond the noise ({imp:+.3f}; the bar was {bar:.3f})"
    return {"running": "Running", "ended_early": "Ended early: no answer",
            "over_cap": "Stopped at its cost cap: no answer", "failed": "Failed: no answer"}[verdict]


def named_slices(view: dict, privacy: str) -> None:
    """5.2 D5 (plan §11): declared slice names are the user's own words. At privacy off the view keeps them and a
    turn-down by the slice guard names its slice ("Made slice mondays worse by ..."); at semi and full the names are
    None and every line says "slice N of M" (counts and indexes only, as stored)."""
    slices = view.get("slices")
    if not isinstance(slices, dict):
        return
    names = list(slices.get("names") or [])
    if privacy != "off":
        slices["names"] = None
        return
    total = len(names)
    for row in view.get("feed") or []:
        index = (row.get("details") or {}).get("slice")
        if type(index) is int and 1 <= index <= total and row["details"].get("gate") == "slice_guard":
            row["text"] = row["text"].replace(f"slice {index} of {total}", f"slice {names[index - 1]}", 1)


def fixed_lines(target: str, active_commit: str) -> list[str]:
    """5.2 D3: the two first lines of every card and promotion summary: the target version's id and the record's active
    commit now ("none", or "unknown" for a card when the record could not be read)."""
    return [f"{TARGET_LINE}{target}", f"{ACTIVE_LINE}{active_commit}"]


def summary_bound(summary: str, target: str, active_commit: str) -> bool:
    """Whether `summary` opens with exactly the fixed lines for this target and active commit (so the signature over its
    hash covers both). A summary without them is refused before any Hello and again at the commit."""
    lines = summary.split("\n") if isinstance(summary, str) else []
    return len(lines) > 2 and lines[:2] == fixed_lines(target, active_commit) and lineage._id(target) \
        and (active_commit in (NO_ACTIVE, UNKNOWN_ACTIVE) or L.COMMIT_RX.fullmatch(active_commit) is not None)


def card_summary(run: LoopRun, card: Mapping, approved: bool, privacy: str, target: str, active_commit: str) -> str:
    runner = run.runner
    spec = runner.spec
    version = card["version"]
    label = loops.split_label(spec, "holdout")
    if card.get("replaces"):  # E-8: the unseen gates compared it with the active version only
        change = (f"Version {version} is better than the active version {card['against']} on {card['items']} {label}, "
                  f"beyond the noise, and builds on version {card['parent']}")
    else:
        change = f"Version {version} beat version {card['against']} on {card['items']} {label} by more than the noise"
    repo = run.meta.get("repo_name") if privacy != "full" else run.meta.get("repo_id")
    goal = spec.goal if privacy == "off" else spec.name  # S-3: the goal is free text; the name is a label
    lines = [*fixed_lines(target, active_commit),
             f"Change: {change}",
             f"Decision: {'approve' if approved else 'turn down'} version {version}",
             *(["After this: the loop builds on it; making it live is a separate step, with Windows Hello"]
               if approved else []),
             f"Loop: {goal} (run {short(run.run_id)})",
             f"Repository: {repo}",
             f"Evidence: {card['improvement']:+.3f} against version {card['against']} on {card['items']} {label}; "
             f"it needed more than +-{card['bar']:.3f} to count",
             looks_line(runner, card, label),
             f"Cost to find: {_money(float(card['cost']))}",
             f"Commit: {runner._version(version)['commit']}",  # fix round L-a: the exact commit the Hello approves
             f"Grader pin: {run.meta['pin']}"]
    return "\n".join(L._ascii_line(line, 300) for line in lines)


# --- 5.2 D3: the promotion words (fixed sentences with numbers; nothing a writer or a grader chose) ------------------------
def golive_words(number: int | None, active_number: int | None, result: Mapping | None, plan: Mapping | None,
                 sentence: str | None, noun: str | None) -> tuple[str, str]:
    """(the go-live card's one question, its recommendation: go_live, keep_active or shadow). With a finished shadow:
    its verdict (the worst plausible difference, one-sided 95 %, against the margin declared before it started); else
    shadow first where it is possible, or why it isn't."""
    v = f"version {number}" if number is not None else "this version"
    a = f"version {active_number}" if active_number is not None else "the active version"
    if result is not None and result["verdict"] in ("no_worse", "worse"):
        items, lower, margin = result["items"], result["lower"], result["margin"]
        words = noun or "items"
        if result["verdict"] == "no_worse":
            return (f"{v.capitalize()} was no worse than {a} on {items} new {words} (at worst {lower:+.2f}; "
                    f"allowed {-margin:+.2f}). Make it live?"), "go_live"
        return (f"{v.capitalize()} may be worse than {a} on {items} new {words} (at worst {lower:+.2f}; allowed "
                f"{-margin:+.2f}). Keeping {a} is recommended. Make {v} live anyway?"), "keep_active"
    before = ""
    if result is not None:  # a shadow that did not finish
        before = {"ended_early": "The last shadow test was ended early. ", "over_cap": "The last shadow test "
                  "reached its cost cap. ", "failed": "The last shadow test failed. "}.get(result["verdict"], "")
    if plan is not None:
        return (f"{before}Shadow test first (recommended): {v} against {a} on {plan['items']} new {plan['noun']} (margin "
                f"{plan['margin']:.2f}). Or make {v} live now?"), "shadow"
    return f"{before}{sentence or 'No shadow test result.'} Make {v} live?", "go_live"


def worn_line(hygiene: Mapping | None) -> str:
    """5.2 D6: the go-live card's sentence when the unseen items are worn ("" otherwise). It never blocks a go-live."""
    if not isinstance(hygiene, Mapping) or hygiene.get("state") != "fresh_set_needed":
        return ""
    return f" {lr.worn_text()}."


def _shadow_line(result: Mapping | None, reason: str | None) -> str:
    if result is None:
        if reason == "ok":
            return "Shadow test: not run (one was possible)"
        return f"Shadow test: none finished ({reason or 'not_run'})"
    lower = "none" if result["lower"] is None else f"{result['lower']:+.4f}"
    mean = "none" if result["mean_diff"] is None else f"{result['mean_diff']:+.4f}"
    return (f"Shadow test: {result['verdict']} on {result['items']} fresh items (batch {result['batch']}); difference "
            f"{mean}, at worst {lower}; margin {result['margin']:.3f}; spent "
            f"{'about ' if result.get('spent_about') else ''}{_money(float(result['spent_usd']))}")


def promotion_summary(action: str, *, repo, privacy: str, entry: Mapping, number: int | None, active: Mapping | None,
                      active_number: int | None, active_commit: str, values: Mapping) -> str:
    """What Hello approves for a go-live, a revert or a shadow start. The two fixed first lines name the target
    version's id and the record's active commit now (the signature covers both); the repo's name only below privacy
    full, the loop's name (a label) and never its goal."""
    v = f"version {number}" if number is not None else "this version"
    a = f"version {active_number}" if active_number is not None else "no version"
    repo_line = f"Repository: {repo.name} (id {repo.id})" if privacy != "full" else f"Repository: id {repo.id}"
    loop_line = f"Loop: {values.get('loop_name') or 'unknown'}"
    now = f"Active now: {a} at commit {active['commit']}" if active is not None else \
        "Active now: none (this is the first version to go live)"
    lines = fixed_lines(entry["id"], active_commit)
    if action == "go_live":
        question, _recommend = golive_words(number, active_number, values["result"], values["plan"],
                                            values["sentence"], values.get("noun"))
        lines += [f"Make {v} live (needs Windows Hello)", question, loop_line, repo_line,
                  f"Version {number}: commit {entry['commit']}", now,
                  _shadow_line(values["result"], values.get("reason")),
                  f"After this: {v} is the active version and new loop runs start from it"
                  + (f"; {a} is kept and can be put back" if active is not None else ""),
                  "Waiting promotion cards on this repository become stale"]
        if values.get("worn"):  # 5.2 D6: said, never a block
            lines.append(lr.worn_text(values.get("noun")))
    elif action == "revert":
        lines += [f"Put {v} back as the active version (needs Windows Hello)",
                  f"{v.capitalize()} was active before; {a}, active now, is kept and can be put back",
                  loop_line, repo_line, f"Version {number}: commit {entry['commit']}", now,
                  f"After this: new loop runs start from {v}; waiting promotion cards on this repository become stale"]
    else:
        plan = values["plan"]
        lines += [f"Shadow test {v} against {a} (needs Windows Hello)",
                  f"Test, declared now: {v} passes if it is no worse than {a} by more than {plan['margin']:.3f} on the "
                  f"loop's score (one-sided 95 %)",
                  f"Fresh items: {plan['items']} new {plan['noun']}, batch {plan['batch']} under grader pin "
                  f"{plan['pin'][:7]} (the test needs at least {plan['needed']}, sized from the noise already "
                  f"measured)",
                  f"Cost cap: {_money(float(plan['cost_cap']))} (estimate about {_money(float(plan['estimate']))})",
                  "While it runs: no new loop run on this repository; you can end it early (the active version stays)",
                  loop_line, repo_line, f"Version {number}: commit {entry['commit']}", now,
                  f"Grader pin: {plan['pin']}"]
    return "\n".join(L._ascii_line(line, 300) for line in lines)
