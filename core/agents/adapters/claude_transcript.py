"""Claude Code transcript adapter: ~/.claude/projects/**.jsonl -> normalised, metadata-only events.

What it reads (and ONLY this; every open goes through scope_kind()):
    projects/<project>/<session>.jsonl                      the session's transcript
    projects/<project>/<session>/subagents/agent-<id>.jsonl a subagent's transcript
    projects/<project>/<session>/subagents/agent-<id>.meta.json   its small descriptor
It never opens tool-results/, file-history/, session-env/, shell-snapshots/, memory/, any .key file, ~/.claude.json, and it
never opens a path it read from a record (a cwd in a transcript is attacker-writable). Links and junctions are refused.

What it keeps: an allowlist of metadata keys per record type (see ALLOWED_*). Every other key is dropped in memory and
counted. Strings that survive go through the Sanitizer (enum or strict regex, else "other"; secret-shaped text is never kept;
cwd and git branch are only ever stored as salted hashes). Errors are logged as exception TYPES and counts, never `str(e)`.

How it reads: byte offsets. Lines split on b"\\n" only (U+2028 inside a JSON string is not a line break). A half-written last
line is held back until it is complete. A rewrite (new file index, a shorter file, or a different first 4 KB) resets the cursor;
ids are deterministic, so re-reading creates no duplicates. A line over max_line_bytes is skipped by streaming past it (counted),
so memory stays bounded. No handle is kept between polls and the handle shares DELETE (see _fileio).
"""

import json
import logging
import os
import re
import time
from collections import Counter, namedtuple
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .. import projects, schema
from ..cursor import HEAD_BYTES, Cursor, head_hash
from ..redact import VERSION as REDACTION_VERSION
from ..salt import Salt
from ..sanitize import Sanitizer
from ..store import to_ts, utc_now
from .. import test_scope
from . import _fileio

log = logging.getLogger("core.agents.adapters.claude_transcript")

SOURCE_KIND = "claude.transcript"
AGENT_KIND = "claude-code"
ADAPTER_VERSION = "1.17.0"  # 1.1.0 (A6): usage.cache_write_1h; 1.3.0 (A3b): folded project hash, opt-in run.title;
# 1.8.0 (5.2 BG): bg.started / bg.ended (a background command or agent, its label only; see classify_command)
# 1.9.0 (5.2 ETA fix round): bg.started.scope (suite | focused, classify_scope), bg.ended.how (notice | stop | error);
#   a command sent to the background mid-run starts at its call's time
# 1.10.0 (5.2 BW): wake-ups (ScheduleWakeup) and monitors (Monitor) are background items (label other, bg.started.wait
#   and limit_s); a background agent's notice whose status is not "completed" ends it as a stop
# 1.11.0 (5.2 TL): a full run's options no longer make its scope "focused" (`-W ignore::X`, `--deselect=a::b`)
# 1.12.0 (5.2 TL fix round 2): tool.started.label_call (a Bash call running tools/turn_label.py; a fixed bool)
# 1.13.0 (5.2 FN): bg.notice, one per completion notice of a background agent (the first and each later one), with its
#   fixed state (finished | waiting) from the harness's summary wording (NOTICE_PHRASES)
# 1.14.0 (5.2 WN): this repo's test scripts (`python tools/mutation_check.py`, `tools/remote_tests.py pytest|mutants`
#   without --detach, `remote_tests.py fetch --wait`) are test runs: label tests and NO scope (never timed: SCRIPT_RUN).
#   Items stored before keep their label "other" (no refold needed: the new label applies to runs read after the update)
# 1.15.0 (5.2 SF2): a pytest run is "suite" only over the whole suite (_pytest_focused): a folder, `-m`, `--lf`, `-x`
#   and a word it cannot place make it "focused". Items stored before keep their old scope
# 1.16.0 (5.2 FX4): a read window that stops short of the file's end saves the offset it reached as the cursor's size
#   (only the window that reaches the end saves the file's own size), so a pass cut short (a kill, a crash, a restart, a
#   failed store write, a clean stop) reads on from the cursor next time; a cursor stored before with its offset short of
#   its size is read on from its offset once per process (_tail_due), which also heals the gaps those left
# 1.17.0 (5.2 SL): bg.started.where on a test item run in the main checkout or in one of its side-session worktrees
#   ("main" | "wt-<12 hex>", test_scope.checkout_where: no path, no name); the one pytest scope rule is test_scope.py;
#   bg.started.untimed (true) on a test script's run, so the board never shows a pytest child's counts for it
# 1.4.0 (A3d): extra roots (the enterprise install's agent-mode sessions), each with its own agent kind and cursor key;
# 1.5.0 (stage 4 hand checks): a subagent ends once PER FINISH (a resumed one ends again), opt-in subagent description title
# 1.6.0 (wi-p): a cwd in one of MissionControl's worktrees is hashed as its launch repo's project (projects.LaunchFold)
# 1.7.0 (wi-q): a cwd in a loop's work folder is hashed as the loop repo's project (projects.LoopFold, the loop row's own)

# --- read scope ------------------------------------------------------------------------------------------------------
_NAME = r"[A-Za-z0-9_-]{1,64}"
_PROJECT = r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,199}"
_UUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
SCOPE = {
    "main": re.compile(rf"^projects/{_PROJECT}/{_NAME}\.jsonl$"),
    "sub": re.compile(rf"^projects/{_PROJECT}/{_UUID}/subagents/agent-{_NAME}\.jsonl$"),
    "meta": re.compile(rf"^projects/{_PROJECT}/{_UUID}/subagents/agent-{_NAME}\.meta\.json$"),
}
_PROJECT_RX = re.compile(rf"^{_PROJECT}$")
_MAIN_RX = re.compile(rf"^({_NAME})\.jsonl$")
_SESSION_RX = re.compile(rf"^{_UUID}$")
_SUB_RX = re.compile(rf"^agent-({_NAME})\.jsonl$")


def scope_kind(rel: str) -> str | None:
    """"main" | "sub" | "meta" if the posix-style path relative to the .claude folder is a file this adapter may open."""
    for kind, pattern in SCOPE.items():
        if pattern.match(rel):
            return kind
    return None


EXTRA_ACTIVE_S = 300.0  # A3d: an extra root that changed this recently is listed on every pass
EXTRA_IDLE_S = 300.0  # A3d: an idle extra root is listed at least this often (a backstop: activity its registry
# child sees lists it at once, through root_touched; measured: relisting 256 idle roots every 30 s cost ~0.7 % of a core)


def _between(base: Path, rel: str) -> list[Path]:
    """A3d: the folders from `base` (exclusive) down to the file `rel` names (exclusive): what must be plain folders."""
    parts = rel.split("/")[:-1]
    return [base.joinpath(*parts[:i + 1]) for i in range(len(parts))]


@dataclass(frozen=True)
class Root:
    """A3d: an extra `.claude` folder this adapter reads (an agent-mode session of the enterprise install, found by
    claude_3p.RootWatch). Its key is part of every cursor id (inside the salted HMAC), so the same relative path in two
    sessions never shares a cursor; it has its own agent kind; its chain of folders is lstat'ed again before every open
    (a link or junction anywhere refuses the read). `host_paths_only`: a cwd that is not a Windows path (the agent-mode
    VM's own folders) names no project. The main root (~/.claude) is no Root: its sources have root None, and its cursor
    ids are exactly what they were before A3d."""
    path: Path
    key: str
    agent_kind: str
    chain: tuple = ()
    host_paths_only: bool = True


@dataclass(frozen=True)
class Source:
    rel: str  # posix path relative to its .claude folder: the scope rules apply to it; with the root key, the cursor id
    path: Path
    kind: str  # "main" | "sub"
    session_hint: str  # file stem (main) or the session folder name (sub)
    agent_id: str | None = None
    root: Root | None = None  # None: the main root

    @property
    def uid(self) -> str:
        """Unique across roots: the main root's rel as before, an extra root's `<key>|<rel>` (memory keys only)."""
        return self.rel if self.root is None else f"{self.root.key}|{self.rel}"

    @property
    def agent_kind(self) -> str:
        return AGENT_KIND if self.root is None else self.root.agent_kind


Key = namedtuple("Key", "raw id")  # an id used as a native key: `raw` only feeds the UUIDv5, `id` is what gets stored


@dataclass
class Batch:
    events: list
    cursor: Cursor | None


# 5.2 HL: the pause a poll yields between two files when its consumer's seam asks for one (between_files): no events, no
# cursor, nothing to store. Told apart by identity (`batch is PAUSE`); only a consumer that set the seam ever sees it.
PAUSE = Batch([], None)


# --- allowlists ------------------------------------------------------------------------------------------------------
COMMON = {"type", "subtype", "uuid", "parentUuid", "logicalParentUuid", "sessionId", "timestamp", "cwd", "gitBranch",
          "version", "entrypoint", "userType", "isSidechain", "agentId"}
ALLOWED_ASSISTANT = COMMON | {"message", "requestId", "requestedModel", "effort", "thinkingDurationMs",
                              "isApiErrorMessage", "apiErrorStatus"}
ALLOWED_USER = COMMON | {"message", "permissionDecision", "toolDenialKind", "toolUseResult"}
ALLOWED_SYSTEM = COMMON | {"retryAttempt", "maxRetries", "retryInMs", "apiErrorStatus", "error"}
ALLOWED_API_REQUEST = COMMON | {"shapeHash"}
ALLOWED_MESSAGE = {"id", "model", "role", "stop_reason", "usage", "content"}
IGNORED_MESSAGE = {"type", "stop_sequence", "container", "context_management"}  # known, deliberately unread: not counted
ALLOWED_USAGE = {"input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"}
IGNORED_USAGE = {"service_tier", "cache_creation", "server_tool_use", "iterations", "speed", "inference_geo",
                 "output_tokens_details"}
ALLOWED_PERMISSION = {"decision", "source", "reasonType", "ruleSource", "grantScope", "reasonCode"}
ALLOWED_META = {"agentType", "model", "finished", "spawnDepth", "toolUseId"}
IGNORED_META = {"isBuiltIn", "requestShape", "requestNonInteractive", "pickedEffortModel",
                "description"}  # hand checks: `description` is read only while the titles opt-in is on (a run.title)
# hand checks (a resumed subagent): when a LATER end (after a resume) is recorded. The first end stays immediate, as before
# 1.5.0. A subagent's transcript does NOT say when it finished: in every finished file surveyed (counts only) the newest
# records are a tool call and its result (the final answer goes to the parent, not to this file), and meta.json keeps
# saying finished while a resumed subagent works again. Two signals end it, at the transcript's newest time:
#  1. meta.json was REWRITTEN since the last end, at (or after) the transcript's last write (META_SLACK_NS). Claude Code
#     writes meta.json when a subagent finishes: in the surveyed files its mtime is within a second of the transcript's
#     newest record in 127 of 130, and in the files that look resumed it moved on to the later finish (counts only).
#  2. the fallback, when meta.json was not rewritten: the transcript file has not changed for SUB_QUIET_S. 15 minutes:
#     longer than Claude Code's longest foreground tool call (10 minutes) plus thinking, so a pause inside one resume (a
#     long Bash call) never ends it. Waiting costs nothing visible: this adapter emits no run.status and activity never
#     reopens an observed run, so a later transcript end only matters when a hook SubagentStop was lost.
# Quiet is the age of the file's mtime on the collector's clock (never the transcript's own times); an mtime more than
# FUTURE_SLACK_S ahead of the collector's clock (a VM root whose clock runs ahead) counts as quiet, so it never waits
# forever (a waiting file is looked at on every poll).
SUB_QUIET_S = 15 * 60.0
META_SLACK_NS = 2_000_000_000
FUTURE_SLACK_S = 60.0
SUB_TITLE_SOURCE = "subagent-description"  # hand checks: the run.title source of a subagent's meta.json description
SUB_PREFIX = "sub:"  # state key of a subagent run: sub:<session>
HANDLED_TYPES = {"assistant", "user", "system", "api-request"}
IGNORED_TYPES = {"attachment", "custom-title", "last-prompt", "agent-name", "atis-latch", "api-request-blob",
                 "queue-operation", "file-history-delta", "file-history-snapshot", "relocated", "mode", "tools-used",
                 "api-request-shape", "cost-state", "frame-link", "summary", "ai-title"}
KNOWN_TYPES = HANDLED_TYPES | IGNORED_TYPES
ALLOWED_BY_TYPE = {"assistant": ALLOWED_ASSISTANT, "user": ALLOWED_USER, "system": ALLOWED_SYSTEM,
                   "api-request": ALLOWED_API_REQUEST}
MAX_BLOCKS = 200
MAX_META_BYTES = 64 * 1024
MAX_STARTED = 16
# A3b: with the user's titles opt-in ON, these record types give a run.title (their title field ONLY); with it off they
# stay ignored records, read for nothing. A8: ai-title (Claude's automatic title) under exactly the same rules; readers
# let a title the user set (custom-title, agent-name) win over it (schema.AUTO_TITLE_SOURCES).
TITLE_TYPES = {"custom-title": "customTitle", "agent-name": "agentName", "ai-title": "aiTitle"}
UNKNOWN_TYPE_RX = re.compile(r"[a-z][a-z0-9-]{0,40}")  # used with fullmatch: "$" would also accept a trailing newline

MIN_TS, MAX_TS = "2000-01-01T00:00:00.000Z", "2100-01-01T00:00:00.000Z"

# A3c: the start pass reads at most this much of each transcript's start for its first cwd (a session's cwd is on its first
# records; a file whose first complete lines carry none simply gets no suggestion)
HEAD_SCAN_BYTES = 16 * 1024
_CWD_BYTES = b'"cwd"'
# A3c review R1: the first line with a cwd is often the first user prompt, which can pass HEAD_SCAN_BYTES (a long prompt,
# a pasted image). Claude Code writes `cwd` before `message`, so in a line cut at the limit the cwd's JSON string literal
# is usually whole: take it with this bounded pattern and decode only that literal. An unescaped `"cwd":` cannot occur
# inside a JSON string, so a match is a key (its value is still only text, hashed and cut in memory, never opened).
_CWD_LITERAL = re.compile(rb'"cwd"\s*:\s*("(?:[^"\\\x00-\x1f]|\\.){1,1024}")')


# --- 5.2 BG: background work (docs/briefs/s5-2-background-work.md) ---------------------------------------------------------
# What starts an item: a Bash or PowerShell call with input.run_in_background true (its command classified here, below,
# into "tests" or "other" and dropped at once), an Agent (or Task) call with run_in_background true ("agent"), or a
# command call whose result says it went to the background (toolUseResult.backgroundTaskId: a long command the user sent
# to the background) or an agent call whose result says it was launched async. What ends it: the completion notice
# Claude Code writes when the work ends (a <task-notification> in a user record or an enqueued queue-operation, naming the
# task id or the call's tool_use_id, with any status but "running"), a stop (KillShell / KillBash / TaskStop naming the
# task), or a background start whose result is an error (it never ran). Only the label, the start and end times and an
# opaque pairing key (the cursor key's HMAC of the tool_use_id) are kept; the command, its description, the notice's
# text and every id are read here, in memory, and dropped. The run's end and staleness and a 6 h cap close the rest
# (projections.BG_CAP_S).
BG_COMMAND_TOOLS = frozenset({"Bash", "PowerShell"})
BG_AGENT_TOOLS = frozenset({"Agent", "Task"})
BG_STOP_TOOLS = frozenset({"KillShell", "KillBash", "TaskStop"})
BG_STOP_KEYS = ("task_id", "shell_id", "bash_id")
BG_KILLED_STATUSES = frozenset({"killed", "stopped", "cancelled", "canceled"})  # a notice that is a stop (ETA fix round)
AGENT_DONE_STATUS = "completed"  # 5.2 BW: a background agent's notice with any other status (failed, ...) is a stop
# 5.2 BW: a wake-up or a monitor is a background item (label "other", `wait` its kind). Only the tool name, the numbers
# below and ScheduleWakeup's `stop` are read from the call; never its prompt, reason, command or description. A wake-up
# starts at its call and ends at the session's next prompt (a user record that is no tool result, no notice and no meta
# record: the wake-up fired, or the user wrote), at a ScheduleWakeup with stop true, or when a new one replaces it; a
# monitor ends at its notice or a stop. Either ends at its result when the call failed. The projection also closes it
# by itself after its own limit (projections.WAIT_MARGIN_S).
WAKEUP_TOOL, MONITOR_TOOL = "ScheduleWakeup", "Monitor"
WAIT_WAKEUP, WAIT_MONITOR = "wakeup", "monitor"
WAKEUP_DELAY_S = (60, 3600)  # ScheduleWakeup clamps its delaySeconds to this; absent or not a number: the longest
MONITOR_TIMEOUT_MS = (1000, 1_800_000, 300_000)  # Monitor's timeout_ms: least, the harness's cap, the default
PERSISTENT_MONITOR_S = 6 * 3600  # (review) a Monitor with persistent: true has no timeout: the 6 h cap (BG_CAP_S)
# (review) a user record whose every text starts with one of these is no new turn: a local command's output or
# caveat, an interrupt marker (only the start is compared, nothing is kept)
NOT_A_TURN = ("<local-command-", "[Request interrupted")
MAX_BG = 32  # per file, in the cursor's extra: open items, remembered command labels, task ids
BG_NOTICE = "<task-notification>"
BG_NOTICE_SCAN = 4096  # characters read after the marker (the ids and the status come first)
_BG_TASK_RX = re.compile(r"<task-id>\s*([A-Za-z0-9_.:-]{1,128})\s*</task-id>")
_BG_TOOL_RX = re.compile(r"<tool-use-id>\s*([A-Za-z0-9_.:-]{1,128})\s*</tool-use-id>")
_BG_STATUS_RX = re.compile(r"<status>\s*([A-Za-z_]{1,32})\s*</status>")
_BG_ID_RX = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
# 5.2 FN (docs/briefs/s5-2-finished-notice.md): a background agent's notice with status "completed" says in its summary
# how the helper stopped, in the harness's own fixed words after the quoted description (Claude Code 2.1.x):
# `Agent "<description>" finished` (no background work of its own left) or `Agent "<description>" is waiting on its own
# background work`. Only the summary's start and its fixed tail are compared (a quote may come escaped); the description
# is never kept. Anything else (an older wording, a turn limit, a stop) gives no state: no bg.notice.
NOTICE_LEAD = "Agent "
NOTICE_PHRASES = (("finished", "finished"), ("is waiting on its own background work", "waiting"))
NOTICE_QUOTES = ('"', "&quot;")
MAX_QUEUED = 8  # per agent item: enqueued notices whose delivered copy is still to come (the cursor's bg_queued)
_QUEUED_RX = re.compile(rf"^[fw]{{1,{MAX_QUEUED}}}$")  # their states' first letters, oldest first

# The classifier: "tests" when any command in the line (split on ; & && | || and new lines, outside quotes) runs a plain
# test runner, else "other". A program is its file name without folder and extension, lower case; leading VAR=value
# words, `env`, `time`, `nohup`, `call`, `cmd /c` and `uv|poetry|pipenv|pdm|hatch|rye run` are looked through. Only the
# first program word of each command counts, so `cat pytest.ini`, `echo vitest` and a script whose path holds "test"
# are "other".
CLASSIFY_CHARS = 8192  # a longer command is classified on its start
TEST_LABEL, OTHER_LABEL, AGENT_LABEL = "tests", "other", "agent"
TEST_PROGRAMS = frozenset({"pytest", "py.test", "vitest", "jest"})
TEST_SUBCOMMANDS = {"cargo": frozenset({"test", "nextest"}), "go": frozenset({"test"}), "dotnet": frozenset({"test"}),
                    "playwright": frozenset({"test"})}
PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
PM_TEST_SCRIPTS = frozenset({"test", "t", "verify"})  # `pnpm verify` is this repo's check; `test:e2e` and the like too
PM_VALUE_OPTIONS = frozenset({"-c", "-C", "--dir", "--filter", "-F", "--prefix", "--cwd", "--workspace"})
PM_VALUE_OPTIONS_BY = {"npm": PM_VALUE_OPTIONS | {"-w"}}  # npm's -w names a workspace; pnpm's -w is a flag
PACKAGE_RUNNERS = frozenset({"npx", "pnpx", "bunx"})
PY_TEST_MODULES = frozenset({"pytest", "unittest"})
# 5.2 WN: this repo's own test scripts, run by a Python (as a script or a `-m` module) or directly, are test runs:
#   * tools/mutation_check.py, unless it only lists, checks, merges or prints its help (a quick call);
#   * tools/remote_tests.py `pytest` and `mutants` without --detach (a detached start returns within seconds), and
#     `fetch --wait` (the call that waits for the run on the spare PC to end). `sync`, `setup`, `status`, a plain
#     `fetch` and a detached start are other.
# Only the script's own words count (not the ones after `--`, which go to pytest), and argparse's unique prefixes of a
# flag (`--det`) count as the flag. Such a run's scope is SCOPE_UNTIMED: its bg.started carries no scope, so the estimate
# (eta.py) neither times it nor learns from it (a mutation or remote run takes far longer than a local suite).
MUTATION_SCRIPT, REMOTE_SCRIPT = "mutation_check.py", "remote_tests.py"
MUTATION_QUICK_FLAGS = (("--list", 4), ("--check", 4), ("--merge", 4), ("--help", 3), ("-h", 2))  # (flag, unique prefix)
REMOTE_VALUE_OPTIONS = frozenset({"--host", "--root", "--remote-python"})  # its own options before its command
REMOTE_RUNS = frozenset({"pytest", "mutants"})
SCRIPT_RUN = "script"  # _bg_is_test's truthy answer for such a run (classify_scope reads it)
RUN_WRAPPERS = frozenset({"uv", "poetry", "pipenv", "pdm", "hatch", "rye"})
PLAIN_WRAPPERS = frozenset({"env", "time", "nohup", "call", "command", "exec", "nice"})
WRAPPER_VALUE_OPTIONS = {"env": frozenset({"-u", "--unset", "-C", "--chdir"}), "nice": frozenset({"-n"}),
                         "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"})}
RUN_VALUE_OPTIONS = frozenset({"--with", "--python", "-p", "--project", "--directory", "--env-file", "--group",
                               "--extra", "--package", "--with-requirements", "-e", "--env"})
SHELL_KEYWORDS = frozenset({"if", "then", "do", "else", "elif", "while", "until", "!"})  # (fix round 4)
SHELLS = frozenset({"bash", "sh", "zsh", "dash"})  # `bash -c "pytest -q"`: the one string is read again
POWERSHELLS = frozenset({"powershell", "pwsh"})  # `pwsh -Command "pytest"`
_PROGRAM_EXT = (".exe", ".cmd", ".bat", ".ps1", ".com")
_PYTHON_RX = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|pythonw|py)$")
_ASSIGN_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_MAX_DEPTH = 4


def _bg_segments(text: str) -> list[str]:
    """The commands in a line: split on new lines, ;, &, | (so && and || too) outside single or double quotes. Fix
    round 4: a block's braces split too (`if ($?) { pytest }`), but never a `${VAR}` (its `}` only closes it)."""
    out, cur, quote, blocks, names, prev = [], [], None, 0, 0, ""
    for ch in text:
        last, prev = prev, ch
        if quote is None and ch == "{" and last == "$":
            names += 1  # a `${VAR}`: a part of the word
        elif quote is None and ch == "}" and names > 0:
            names -= 1
        elif quote is None and (ch == "{" or (ch == "}" and blocks > 0)):
            blocks += 1 if ch == "{" else -1
            out.append("".join(cur))
            cur = []
            continue
        if quote is not None:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur.append(ch)
        elif ch in "\n\r;&|":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [s for s in out if s.strip()]


def _bg_words(segment: str) -> list[str]:
    """Words split on white space outside quotes, the quotes removed."""
    words, cur, quote, any_ = [], [], None, False
    for ch in segment:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in "\"'":
            quote, any_ = ch, True
        elif ch.isspace():
            if cur or any_:
                words.append("".join(cur))
            cur, any_ = [], False
        else:
            cur.append(ch)
    if cur or any_:
        words.append("".join(cur))
    return [w.strip("(){}") for w in words if w.strip("(){}")]  # a subshell's brackets: `(cd x && pytest)`


def _bg_program(word: str) -> str:
    name = word.lstrip("({").rstrip(")}").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in _PROGRAM_EXT:
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _bg_operands(args: list[str], value_options=frozenset()) -> list[str]:
    """The words that are not options (an option in `value_options` also takes the word after it)."""
    out, skip = [], False
    for word in args:
        if skip:
            skip = False
            continue
        if word.startswith("-"):
            skip = word in value_options
            continue
        out.append(word)
    return out


def _bg_flag(words: list[str], flag: str, unique: int) -> bool:
    """5.2 WN: a word is `flag` or argparse's prefix of it at least `unique` characters long."""
    return any(len(w) >= unique and flag.startswith(w) for w in words)


def _bg_test_script(words: list[str]):
    """5.2 WN: SCRIPT_RUN when the words run one of this repo's test scripts as a test run (MUTATION_SCRIPT,
    REMOTE_SCRIPT: see there), else False. words[0] is the script, the rest its arguments."""
    if not words:
        return False
    script, args = _bg_program(words[0]), words[1:]
    own = args[:args.index("--")] if "--" in args else args  # (the words after `--` go to pytest)
    if script == MUTATION_SCRIPT:
        return False if any(_bg_flag(own, flag, n) for flag, n in MUTATION_QUICK_FLAGS) else SCRIPT_RUN
    if script != REMOTE_SCRIPT:
        return False
    rest = _bg_operands(own, REMOTE_VALUE_OPTIONS)
    if not rest:
        return False
    if rest[0] in REMOTE_RUNS:
        return False if _bg_flag(own, "--detach", 3) else SCRIPT_RUN
    return SCRIPT_RUN if rest[0] == "fetch" and _bg_flag(own, "--wait", 3) else False


def _bg_any(found):
    """5.2 WN: any() over _bg_is_test answers that keeps SCRIPT_RUN (a command string holding one of this repo's test
    script runs is one too)."""
    found = [f for f in found if f]
    return SCRIPT_RUN if SCRIPT_RUN in found else bool(found)


def _bg_is_test(words: list[str], depth: int = 0):
    """True (a plain test runner), SCRIPT_RUN (5.2 WN: one of this repo's test scripts) or False."""
    while words and (_ASSIGN_RX.match(words[0]) or words[0].lower() in SHELL_KEYWORDS):
        words = words[1:]  # VAR=value before the program; fix round 4: `if`, `then`, `do`, `else` and the like
    if not words or depth > _MAX_DEPTH:
        return False
    prog, args = _bg_program(words[0]), words[1:]
    if prog in PLAIN_WRAPPERS or prog == "timeout":
        skip, i = False, 0
        for i, word in enumerate(args):  # the wrapper's own options (and their values) come first
            if skip:
                skip = False
            elif word.startswith("-") or (prog == "env" and _ASSIGN_RX.match(word)):
                skip = word in WRAPPER_VALUE_OPTIONS.get(prog, ())
            else:
                break
        else:
            i = len(args)
        rest = args[i:]
        if prog == "command" and any(w in ("-v", "-V") for w in args[:i]):
            return False  # `command -v pytest` only asks where it is
        if prog == "timeout":
            rest = rest[1:]  # its duration
        return _bg_is_test(rest, depth + 1)
    if prog in SHELLS or prog in POWERSHELLS:
        flags = ("-c",) if prog in SHELLS else ("-c", "-command")
        for i, word in enumerate(args):
            if word.lower() in flags:
                return i + 1 < len(args) and _bg_any(
                    _bg_is_test(_bg_words(seg), depth + 1) for seg in _bg_segments(" ".join(args[i + 1:])))
            if not word.startswith("-"):
                return False  # a script file
        return False
    if prog == "cmd" and args and args[0].lower() in ("/c", "/k"):
        return _bg_any(_bg_is_test(_bg_words(seg), depth + 1) for seg in _bg_segments(" ".join(args[1:])))
    if prog in RUN_WRAPPERS:
        rest = _bg_operands(args)
        if not rest or rest[0] != "run":
            return False
        after = args[args.index("run") + 1:]
        skip, i = False, 0
        for i, word in enumerate(after):  # `uv run --with x pytest`: run's own options first
            if skip:
                skip = False
            elif word.startswith("-"):
                skip = word in RUN_VALUE_OPTIONS
            else:
                break
        else:
            i = len(after)
        return _bg_is_test(after[i:], depth + 1)
    if prog in TEST_PROGRAMS:
        return True
    if prog in TEST_SUBCOMMANDS:
        rest = _bg_operands(args)
        return bool(rest) and rest[0].lower() in TEST_SUBCOMMANDS[prog]
    if prog in PACKAGE_RUNNERS:
        return _bg_is_test(_bg_operands(args), depth + 1)
    if prog in PACKAGE_MANAGERS:
        rest = _bg_operands(args, PM_VALUE_OPTIONS_BY.get(prog, PM_VALUE_OPTIONS))
        if rest and prog == "yarn" and rest[0].lower() == "workspace":
            rest = rest[2:]  # `yarn workspace web test`
        if not rest:
            return False
        sub = rest[0].lower()
        if sub in ("exec", "dlx", "x"):
            return _bg_is_test(rest[1:], depth + 1)
        if sub in ("run", "run-script"):
            sub = rest[1].lower() if len(rest) > 1 else ""
        if sub in PM_TEST_SCRIPTS or sub.startswith("test:"):
            return True
        return _bg_is_test(rest, depth + 1)  # `pnpm vitest run`, `yarn playwright test`: the package's own program
    if _PYTHON_RX.fullmatch(prog):
        skip = False
        for i, word in enumerate(args):
            if skip:
                skip = False
                continue
            if word == "-m":  # (5.2 WN: `-m tools.mutation_check` is the script's module form)
                return i + 1 < len(args) and (args[i + 1] in PY_TEST_MODULES or _bg_test_script(
                    [args[i + 1].rsplit(".", 1)[-1] + ".py", *args[i + 2:]]))
            if word == "-c":
                return False  # code on the line
            if not word.startswith("-"):  # a script (a path holding "test" is not a test runner; 5.2 WN: this repo's
                return _bg_test_script(args[i:])  # own test scripts are)
            skip = word in ("-W", "-X")
        return False
    return _bg_test_script(words)  # 5.2 WN: the script run directly


# 5.2 ETA fix round: a test command's scope, so a quick focused run and a full suite never share one estimate. "focused"
# when every test command in the line names a test file (a word ending in a source file extension), a node id (`::`)
# or pytest's -k; else "suite" (`pytest -n 6 -q`, `pnpm verify`, `pytest tests`, and a line that also runs a suite: the
# suite is most of its time). A value given to an option (`-c e2e/playwright.config.ts`, `--ignore tests/test_slow.py`)
# and a redirect's target (`> out.py`) name no test. Read like the label, then dropped.
SCOPE_SUITE, SCOPE_FOCUSED = "suite", "focused"
SCOPE_UNTIMED = "untimed"  # 5.2 WN: a test script's run (SCRIPT_RUN): its bg.started carries no scope (eta.py: untimed)
TEST_FILE_EXT = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
SCOPE_VALUE_OPTIONS, _REDIRECT_RX = test_scope.SCOPE_VALUE_OPTIONS, test_scope.REDIRECT_RX  # (5.2 SL: the one rule, test_scope.py)


# 5.2 SF2: a pytest run is "suite" only when it runs the whole suite: every word after `pytest` (or a Python's
# `-m pytest`) is an option that neither selects nor stops early (`-n 6`, `-q`, `--tb=short`, `-p no:x`, `--ignore x`,
# `--deselect a::b`, `-W ignore::X`, `--cov`), such an option's value, a redirect, or the suite root (`tests`, `.`, a path
# ending in `/tests`). Anything else is "focused": a folder, file or node id, `-k`, `-m` (a marker), `--lf`, `--sw`,
# `-x` (also inside `-xq`), `--maxfail`, `--co`, and any word it cannot place (an unknown option's separate value too:
# an unknown shape is never filed as a full suite). Other runners keep the rule of _bg_focused.
PYTEST_PROGRAMS = test_scope.PYTEST_PROGRAMS  # (5.2 SL: the words after it go to test_scope.pytest_focused)


def _pytest_args(words: list[str]) -> list[str] | None:
    """5.2 SF2: the words after `pytest` (the program, past any wrapper) or after a Python's `-m pytest`, else None."""
    python = False
    for i, word in enumerate(words):
        prog = _bg_program(word)
        if prog in PYTEST_PROGRAMS:
            return words[i + 1:]
        if _PYTHON_RX.fullmatch(prog):
            python = True
        elif python and word == "-m":
            return words[i + 2:] if i + 1 < len(words) and words[i + 1] == "pytest" else None
    return None


def _bg_focused(words: list[str], depth: int = 0) -> bool:
    """True when the words of a test command name a test file, a node id or -k (a quoted command string, as in
    `bash -c "pytest x.py"`, is read again, its test commands only). 5.2 SF2: a pytest run follows _pytest_focused."""
    py = _pytest_args(words)
    if py is not None:
        return test_scope.pytest_focused(py)
    skip = False
    for word in words[1:]:
        if any(ch.isspace() for ch in word):  # a command string (`bash -c "..."`), read again whatever came before
            skip = False
            if depth < _MAX_DEPTH and _bg_line_focused(word, depth + 1):
                return True
            continue
        if skip:  # the value of an option, or a redirect's target: no test named
            skip = False
            continue
        if _REDIRECT_RX.match(word):
            skip = word in (">", ">>", "<", "1>", "2>", "1>>", "2>>", "&>")
            continue
        if word in SCOPE_VALUE_OPTIONS:
            skip = True
            continue
        if word == "-k" or (word.startswith("-k") and not word.startswith("--")):
            return True
        if "::" in word and not word.startswith("-"):  # 5.2 TL: a node id; an option's own value (`--deselect=a::b`,
            return True  # `-Wignore::X`) names none
        if not word.startswith("-") and word.lower().endswith(TEST_FILE_EXT):
            return True
    return False


def _bg_line_focused(text: str, depth: int = 0) -> bool:
    """True when the line runs at least one test command and every one of them is focused."""
    tests = [words for words in (_bg_words(seg) for seg in _bg_segments(text)) if _bg_is_test(words)]
    return bool(tests) and all(_bg_focused(words, depth) for words in tests)


def classify_scope(command) -> str:
    """The fixed scope of a test command: "focused" or "suite", or (5.2 WN) SCOPE_UNTIMED when the line runs one of this
    repo's test scripts (its time is most of the line's; never stored, see _bg_start). Nothing else is kept from it."""
    if not isinstance(command, str):
        return SCOPE_SUITE
    text = command[:CLASSIFY_CHARS]
    if any(_bg_is_test(_bg_words(seg)) == SCRIPT_RUN for seg in _bg_segments(text)):
        return SCOPE_UNTIMED
    return SCOPE_FOCUSED if _bg_line_focused(text) else SCOPE_SUITE


# 5.2 TL fix round 2: a Bash call that runs tools/turn_label.py (`python tools/turn_label.py your-turn`, a venv's
# python.exe, `& "...python.exe" tools\turn_label.py`, the script itself) is marked on its tool.started
# (label_call: true), so the readers can tell the session's own label from a subagent's. Only that fixed bool is kept.
LABEL_SCRIPT = "turn_label.py"
_PY_VALUE_OPTIONS = frozenset({"-W", "-X", "-Q"})


def _is_label_words(words: list[str]) -> bool:
    while words and (words[0].lower() in SHELL_KEYWORDS or _ASSIGN_RX.match(words[0])):  # (VAR=x, `if`: skipped)
        words = words[1:]
    if not words:
        return False
    if _bg_program(words[0]) == LABEL_SCRIPT:
        return True  # the script run directly
    if not _PYTHON_RX.fullmatch(_bg_program(words[0])):
        return False
    skip = False
    for word in words[1:]:  # the interpreter's own options first, then the script it runs
        if skip:
            skip = False
        elif word.startswith("-"):
            if word in ("-c", "-m"):
                return False  # code or a module, not the script
            skip = word in _PY_VALUE_OPTIONS
        else:
            return _bg_program(word) == LABEL_SCRIPT
    return False


def is_label_command(command) -> bool:
    """True when a Bash command line runs tools/turn_label.py. Nothing else is kept from it."""
    if not isinstance(command, str):
        return False
    return any(_is_label_words(_bg_words(seg)) for seg in _bg_segments(command[:CLASSIFY_CHARS]))


def classify_command(command) -> str:
    """The fixed label of a background command: "tests" (a plain test runner) or "other". Nothing else is kept from it."""
    if not isinstance(command, str):
        return OTHER_LABEL
    for segment in _bg_segments(command[:CLASSIFY_CHARS]):
        if _bg_is_test(_bg_words(segment)):
            return TEST_LABEL
    return OTHER_LABEL


def _first_cwd(head: bytes, *, complete: bool) -> str | None:
    """The first string `cwd` of the complete lines in `head` (a cut-off last line is never parsed, unless `complete`:
    the whole file was read). Lines split on b"\\n" only. Nothing is logged; a bad line is skipped."""
    lines = head.split(b"\n")
    cut = None
    if not complete:
        cut = lines.pop()  # read to the limit: nothing says this line ended
    for line in lines:
        if _CWD_BYTES not in line:
            continue  # cheap: most lines are never parsed
        try:
            rec = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            continue
        cwd = rec.get("cwd") if isinstance(rec, dict) else None
        if isinstance(cwd, str):
            return cwd
    if cut is not None and _CWD_BYTES in cut and cut.lstrip()[:1] == b"{":
        match = _CWD_LITERAL.search(cut)
        if match is not None:
            try:
                cwd = json.loads(match.group(1))
            except (ValueError, RecursionError):
                return None
            return cwd if isinstance(cwd, str) else None
    return None


@dataclass
class Stats:
    """Counts only. Names that come from the data are never used as keys, with ONE exception: `unknown_types`, where a
    record type name is kept only if it fully matches UNKNOWN_TYPE_RX (lower-case letters, digits and hyphens, at most 41
    characters: the shape of a record type, never of a sentence, a path or an address); anything else counts as "unnamed".
    It is printed by the dry run only; the collector's health and logs never carry it."""
    files_seen: int = 0
    files_read: int = 0
    unchanged_files: int = 0
    skipped_files: int = 0  # A7 budget: same listing stamp as the last stored, settled pass: no HMAC, cursor or lstat
    lines: int = 0
    malformed_lines: int = 0
    oversized_lines: int = 0
    records: Counter = field(default_factory=Counter)  # known record types by name, plus "unknown"
    ignored_records: int = 0
    unknown_records: int = 0
    # unknown record types by name, but ONLY names shaped like a record type (UNKNOWN_TYPE_RX); anything else is "unnamed".
    # A vendor's new record type is then diagnosable from the dry run without a scratch script.
    unknown_types: Counter = field(default_factory=Counter)
    dropped_fields: int = 0
    events: Counter = field(default_factory=Counter)  # events built, by type
    cursor_resets: int = 0
    read_errors: int = 0
    scope_violations: int = 0
    record_errors: Counter = field(default_factory=Counter)  # by exception class name
    bad_ts: int = 0
    no_native_key: int = 0
    synthetic_skipped: int = 0
    usage_unreadable: int = 0
    subagent_links: int = 0
    titles_kept: int = 0  # run.title events built (titles opt-in on)
    project_folded: int = 0  # run.started whose cwd was a side-session worktree, hashed as its project root
    project_launch_folded: int = 0  # wi-p: a cwd in a MissionControl worktree, hashed as its launch repo's project
    project_loop_folded: int = 0  # wi-q: of those, a cwd in a loop's work folder, hashed as the loop repo's project
    project_unusable: int = 0  # a cwd that was present but not a usable absolute path: the run has no project
    project_vm: int = 0  # A3d: an agent-mode run's cwd that is no host (Windows) path: the run has no project
    root_listings: int = 0  # A3d: extra-root listings (an idle root is listed at most every EXTRA_IDLE_S)
    roots_refused: int = 0  # A3d: an extra root skipped at a listing (a link or junction on its chain, or it is gone)
    head_scanned: int = 0  # A3c: transcripts whose first HEAD_SCAN_BYTES the start pass read for a cwd
    head_no_cwd: int = 0  # A3c: ...and found no complete line with a cwd in them

    def as_counts(self, sanitizer: Sanitizer | None = None) -> dict[str, int]:
        out = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        out.update({f"records.{k}": v for k, v in sorted(self.records.items())})
        out.update({f"events.{k}": v for k, v in sorted(self.events.items())})
        out.update({f"record_errors.{k}": v for k, v in sorted(self.record_errors.items())})
        out.update({f"unknown_types.{k}": v for k, v in sorted(self.unknown_types.items())})
        if sanitizer is not None:
            out["other_values"] = sanitizer.other
            out.update({f"other_by_field.{k}": v for k, v in sorted(sanitizer.other_by_field.items())})
            out["redaction_hits"] = sanitizer.hits
            out["invalid_numbers"] = sanitizer.invalid_numbers
        return out


@dataclass
class _Run:
    run_id: str
    parent_id: str | None
    root_id: str
    link: str | None
    session_id: str | None  # only when it is a UUID
    agent_id: str | None
    attribution: str  # "record": from the record's own sessionId; "path": guessed from the file name or folder
    kind: str = AGENT_KIND  # the agent kind (A3d: claude-code-3p under the enterprise install's roots)


class _FileState:
    """Adapter state kept in the cursor's `extra`: reduced values only (hashes, enums, ids), never raw agent data."""

    def __init__(self, started=None, pending=None, skipping=False, ended=False, last_ts=None, gaps=None, end_ts=None,
                 end_meta=None, bg=None, bg_cmds=None, bg_ids=None, bg_runs=None, bg_calls=None, bg_waits=None):
        # 5.2 BG (opaque keys and fixed labels only, each bounded by MAX_BG): the open background items (item -> label),
        # the label of each recent command or agent call (item -> label: a result may send it to the background later),
        # and each background task's id, as the cursor key's HMAC, -> its item (the notice and a stop name the task)
        self.bg: dict[str, str] = _bg_map(bg)
        self.bg_cmds: dict[str, str] = _bg_map(bg_cmds)
        self.bg_ids: dict[str, str] = _bg_map(bg_ids, labels=False)
        # (fix round 3) a background agent's item -> its subagent's run id (a uuid5, already every event's run_id)
        self.bg_runs: dict[str, str] = _bg_runs(bg_runs)
        # (5.2 ETA fix round) a recent command call's item -> [its call's ts, its scope or None]: a result that sends it
        # to the background later starts the item at the call (the foreground part counts), with the call's scope
        self.bg_calls: dict[str, list] = _bg_calls(bg_calls)
        # (5.2 BW) a wake-up's or a monitor's item -> its kind ("wakeup" | "monitor"), from its call until it ends
        self.bg_waits: dict[str, str] = _bg_waits(bg_waits)
        # (5.2 FN) an agent item -> the states (f | w, oldest first) of its notices read from the queue (enqueued) whose
        # delivered copy (a user record or an attachment) is still to come; that copy then adds no bg.notice of its own
        self.bg_queued: dict[str, str] = {}
        self.started: list[str] = list(started or [])
        self.pending: dict[str, dict] = dict(pending or {})  # runs seen but not yet started
        self.gaps: dict[str, dict] = dict(gaps or {})  # runs started with a null model or shape hash: filled in later
        self.skipping = skipping
        self.ended = ended  # a subagent: a run.ended was emitted (at least one finish)
        self.last_ts = last_ts
        # hand checks (a resumed subagent): the transcript time of the latest run.ended (None: none yet, or a cursor from
        # before 1.5.0 that only knew `ended`)
        self.end_ts: str | None = end_ts if isinstance(end_ts, str) else None
        # the meta.json mtime (ns) at the latest end: a later rewrite is a later finish (None: unknown, or before)
        self.end_meta: int | None = end_meta if isinstance(end_meta, int) and not isinstance(end_meta, bool) else None
        self.waiting = False  # memory only: an end is due once the file has been quiet long enough (never settled)
        self.file_mtime_ns: int | None = None  # memory only: the transcript's mtime at this pass

    def reset(self) -> None:
        self.__init__()

    @classmethod
    def from_extra(cls, extra: dict) -> "_FileState":
        state = cls(extra.get("started"), extra.get("pending"), bool(extra.get("skipping")), bool(extra.get("ended")),
                   extra.get("last_ts"), extra.get("gaps"), extra.get("end_ts"), extra.get("end_meta"),
                   extra.get("bg"), extra.get("bg_cmds"), extra.get("bg_ids"), extra.get("bg_runs"))
        state.bg_calls = _bg_calls(extra.get("bg_calls"))  # 5.2 ETA fix round
        state.bg_waits = _bg_waits(extra.get("bg_waits"))  # 5.2 BW
        state.bg_queued = _bg_queued(extra.get("bg_queued"))  # 5.2 FN
        return state

    def to_extra(self) -> dict:
        gaps = dict(list(self.gaps.items())[-MAX_STARTED:])
        extra = {"started": self.started[-MAX_STARTED:], "pending": self.pending, "skipping": self.skipping,
                 "ended": self.ended, "last_ts": self.last_ts, "gaps": gaps}
        # hand checks: only when known, so a main transcript's cursor (never a subagent's facts) keeps its old shape
        if self.end_ts is not None:
            extra["end_ts"] = self.end_ts
        if self.end_meta is not None:
            extra["end_meta"] = self.end_meta
        for name in ("bg", "bg_cmds", "bg_ids", "bg_runs", "bg_calls", "bg_waits", "bg_queued"):  # 5.2 BG: only when there is any, so older cursors keep their shape
            value = getattr(self, name)
            if value:
                extra[name] = dict(list(value.items())[-MAX_BG:])
        return extra


@dataclass
class _Window:
    """What one open-read-close of a file produced: complete lines, where they end, and whether the file ended."""
    lines: list
    committed: int
    head: bytes
    eof: bool


def window_size(window: _Window, before) -> int:
    """5.2 FX4: the size a window's cursor is stamped with. Only the window that reached the file's end says the file's
    own size (an unchanged file is then skipped, a partial last line included: it waits for the file to grow). A window
    that stopped short of the end says the offset it reached, so a pass cut short after it (a kill, a crash, a restart, a
    failed store write, a clean stop, titles turned off) finds the file "changed" and reads on from the cursor's offset.
    The offset can be past the size this pass started from when the file grew during it: the stamp then differs from
    the file's size on the next pass too, which reads on from the offset (nothing is skipped). Shared with the
    Antigravity transcript adapter."""
    return before.st_size if window.eof else window.committed


def _tail_due(cur, key: str, checked: set) -> bool:
    """5.2 FX4: a cursor whose offset is short of its stamped size, not read on from yet by this process. Before FX4 a pass
    cut short stored the whole file's size with a part-way offset, so the rest of the file was never read; reading on
    once from the offset stores that rest (no duplicate: only lines past the offset are read). A partial last line looks
    the same: it costs at most one read of that line per process and makes no event. A pure test: the cursor is marked
    checked only when this process's read of the file reached its end and that batch was stored (the caller's eof
    branch), so a read on that fails (a store write error, a read error, a stop) is tried again on the next pass."""
    return cur.offset < cur.size and key not in checked


def _reject_constant(_name):
    raise ValueError("non-finite number")


_BG_KEY_RX = re.compile(r"^h:[0-9a-f]{16}$")


def _bg_map(value, *, labels: bool = True) -> dict:
    """5.2 BG: a cursor's bg map as it may be kept: opaque keys to a fixed label (or to another opaque key), at most
    MAX_BG, anything else dropped (a cursor is read back from the store)."""
    if not isinstance(value, dict):
        return {}
    out = {k: v for k, v in value.items() if isinstance(k, str) and _BG_KEY_RX.fullmatch(k) and isinstance(v, str)
           and (v in schema.BG_LABEL if labels else _BG_KEY_RX.fullmatch(v) is not None)}
    return dict(list(out.items())[-MAX_BG:])


def _bg_runs(value) -> dict:
    """5.2 BG fix round 3: a cursor's agent item -> subagent run id map as it may be kept (opaque keys to a UUID)."""
    if not isinstance(value, dict):
        return {}
    out = {k: v for k, v in value.items() if isinstance(k, str) and _BG_KEY_RX.fullmatch(k) and isinstance(v, str)
           and schema.UUID_RX.fullmatch(v) is not None}
    return dict(list(out.items())[-MAX_BG:])


def _bg_calls(value) -> dict:
    """5.2 ETA fix round: a cursor's command call map as it may be kept (opaque keys to [a ts, a fixed scope or None])."""
    if not isinstance(value, dict):
        return {}
    out = {k: [v[0], v[1]] + ([v[2]] if len(v) == 3 and v[2] is not None else []) for k, v in value.items()
           if isinstance(k, str) and _BG_KEY_RX.fullmatch(k)
           and isinstance(v, list) and len(v) in (2, 3) and isinstance(v[0], str) and schema.TS_RX.fullmatch(v[0])
           and (v[1] is None or v[1] in schema.BG_SCOPE or v[1] == SCOPE_UNTIMED)  # (5.2 WN: + untimed)
           and (len(v) == 2 or v[2] is None or (isinstance(v[2], str) and schema.WHERE_RX.fullmatch(v[2])))}  # (5.2 SL)
    return dict(list(out.items())[-MAX_BG:])


def _bg_queued(value) -> dict:
    """5.2 FN: a cursor's queued notices as they may be kept (opaque keys to their states' letters, f | w, oldest
    first, 1..MAX_QUEUED of them)."""
    if not isinstance(value, dict):
        return {}
    out = {k: v for k, v in value.items() if isinstance(k, str) and _BG_KEY_RX.fullmatch(k)
           and isinstance(v, str) and _QUEUED_RX.fullmatch(v) is not None}
    return dict(list(out.items())[-MAX_BG:])


def notice_state(part: str) -> str | None:
    """5.2 FN: "finished" | "waiting" from one notice's summary (NOTICE_PHRASES), else None. Only the summary's lead
    and its fixed tail are compared; nothing of it is kept or returned."""
    start = part.find("<summary>")
    end = part.find("</summary>", start + 1) if start >= 0 else -1
    if end < 0:
        return None
    summary = part[start + len("<summary>"):end].strip()
    if not summary.startswith(NOTICE_LEAD):
        return None
    for phrase, state in NOTICE_PHRASES:
        if any(summary.endswith(f"{quote} {phrase}") for quote in NOTICE_QUOTES):
            return state
    return None


def _bg_waits(value) -> dict:
    """5.2 BW: a cursor's wait map as it may be kept (opaque keys to a fixed kind)."""
    if not isinstance(value, dict):
        return {}
    out = {k: v for k, v in value.items() if isinstance(k, str) and _BG_KEY_RX.fullmatch(k)
           and v in (WAIT_WAKEUP, WAIT_MONITOR)}
    return dict(list(out.items())[-MAX_BG:])


def _number(value) -> float | None:
    """A finite number (never a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (
            float("inf"), float("-inf")):
        return None
    return float(value)


def wait_limit_s(name: str, args: dict) -> int:
    """5.2 BW: a wake-up's or a monitor's own limit in whole seconds, from its input's one number (read as a number
    only): ScheduleWakeup's delaySeconds clamped to WAKEUP_DELAY_S (absent: the longest), Monitor's timeout_ms clamped
    to MONITOR_TIMEOUT_MS (absent: its default); a persistent monitor (persistent: true, a bool only): the 6 h cap."""
    if name == WAKEUP_TOOL:
        delay = _number(args.get("delaySeconds"))
        low, high = WAKEUP_DELAY_S
        return high if delay is None else int(min(max(delay, low), high))
    if args.get("persistent") is True:
        return PERSISTENT_MONITOR_S  # (review) it runs until stopped or the session ends
    low, high, default = MONITOR_TIMEOUT_MS
    timeout = _number(args.get("timeout_ms"))
    return -(-int(min(max(timeout if timeout is not None else default, low), high)) // 1000)


def _bg_put(mapping: dict, key: str, value) -> None:
    """Insert (newest last) and keep at most MAX_BG: the oldest go first."""
    mapping.pop(key, None)
    mapping[key] = value
    while len(mapping) > MAX_BG:
        mapping.pop(next(iter(mapping)))


def _bg_put_run(state: "_FileState", item: str, run_id: str) -> None:
    """5.2 FN (review 2): bg_runs keeps an agent's run after its end (its later notices name it), so at the bound an
    ended agent's link goes first and an open agent's (its stop still closes its items) only when none has ended."""
    mapping = state.bg_runs
    mapping.pop(item, None)
    mapping[item] = run_id
    while len(mapping) > MAX_BG:
        mapping.pop(next((k for k in mapping if k not in state.bg and k != item), next(iter(mapping))))


def _count(obj: dict, allowed: set, ignored: set = frozenset()) -> int:
    return sum(1 for key in obj if key not in allowed and key not in ignored)


class ClaudeTranscriptAdapter:
    def __init__(self, root: Path, salt: Salt, *, clock=utc_now, max_line_bytes: int = 8 * 1024 * 1024,
                 chunk_size: int = 1 << 20, batch_lines: int = 2000, batch_bytes: int = 8 * 1024 * 1024,
                 pending_grace_s: float = 30.0, sub_quiet_s: float = SUB_QUIET_S, titles=None, suggest=None, extra_roots=None, root_touched=None):
        self.root = Path(root)  # the .claude folder (injectable; tests use a temp tree)
        # A3d: extra_roots() -> [Root], the enterprise install's agent-mode sessions (claude_3p.RootWatch: rescanned every
        # 30 s, so this is a cached list); None: only the main root
        self.extra_roots = extra_roots
        # A3d: root_touched(key) -> a counter the registry wrapper bumps on activity in that root (RootWatch.touches); a
        # change lists the root again before its idle backstop. None: only the backstop.
        self.root_touched = root_touched
        # A3c: suggest(project_hash, cwd) -> None, the collector's in-memory suggestion book (core/agents/suggestions.py):
        # it gets the cwd as text (never opened) each time a cwd becomes a project hash. None: nothing is suggested.
        self.suggest = suggest
        # wi-p: projects.LaunchFold (the collector's): a cwd in one of MissionControl's worktrees is its launch repo's
        # project; wi-q: its `loops` also folds a loop's work folder into the loop repo's project. None: no such fold
        # (tests, tools that do not set it)
        self.launch_fold = None
        # 5.2 SL: the main checkout's folder (text; never opened): a test command run in it or in one of its side-session
        # worktrees says so in bg.started.where. Default: the checkout this code runs from. Tests set their own.
        self.checkout_root = test_scope.main_checkout_text(str(Path(__file__).resolve().parents[3]))
        self._where: str | None = None  # (transient) the record being read's checkout word
        # 5.2 HL: between_files() -> bool, asked in a poll before each file that is looked at (the collector's: True when
        # a command waits or its time slice is up); True yields PAUSE there, so the consumer can run its commands within
        # one file, not after a whole pass, which yields nothing for files that did not change. None: never paused.
        self.between_files = None
        # 5.2 HL fix round: on_step(word) -> None, told "discover" before the listing and "file" after it (the collector's
        # writer-stall meter). None: nothing is told.
        self.on_step = None
        self.titles = titles or (lambda: False)  # A3b: the user's titles opt-in (the collector's settings); OFF by default
        self.salt = salt
        self.clock = clock
        self.max_line_bytes = max_line_bytes
        self.chunk_size = chunk_size
        self.batch_lines = batch_lines
        self.batch_bytes = batch_bytes
        self.pending_grace_s = pending_grace_s
        self.sub_quiet_s = sub_quiet_s
        self.sanitizer = Sanitizer(salt)
        self.stats = Stats()
        self._agent_ids: dict[str, str | None] = {}
        # A7 (the idle budget): what the last discover() listed, by rel: (size, mtime_ns) from the directory listing (no
        # extra system call on Windows), and for a subagent file also its meta.json's. A file whose stamp equals the one it
        # had after its last pass ran to the end with every batch stored and no run pending is not looked at again.
        self._listing: dict[str, tuple] = {}
        self._seen: dict[str, tuple] = {}
        self._meta_cache: dict[str, tuple] = {}  # meta rel -> ((size, mtime_ns, index), titles on, parsed meta)
        # hand checks: subagent uid -> the native key of the description title last yielded for it (memory only: a key,
        # never the text), so an unchanged meta.json gives its run.title once per process, not on every poll
        self._sub_titled: dict[str, str] = {}
        self._titles_seen: bool | None = None  # the opt-in at the last poll: a change looks at every subagent again
        self.mono = time.monotonic  # A3d: the extra roots' relisting clock (tests replace it)
        self._extra_cache: dict[str, tuple] = {}  # root key -> (due, last change, sources, listing, touches)
        # 5.2 FX4: files (uid) read to their end by this process with a partial last line held back: not read on again
        # while unchanged (the cursor's offset is short of its stamp by design). Pruned with the listing (_forget_gone)
        self._tails_checked: set[str] = set()

    def forget_emitted(self, *_args) -> None:
        """The collector calls this after a wipe or a failed poll: look at every file again (the cursors decide)."""
        self._seen.clear()
        self._meta_cache.clear()
        self._extra_cache.clear()
        self._sub_titled.clear()

    def titles_purged(self) -> None:
        """The collector purged every stored title (titles turned off): titles turned on again must come back, so the
        description titles are yielded again and every file is looked at again on the next poll."""
        self._seen.clear()
        self._sub_titled.clear()
        self._meta_cache.clear()

    @staticmethod
    def _stamp_of(entry) -> tuple | None:
        try:
            st = entry.stat(follow_symlinks=False)  # served from the directory listing on Windows
        except OSError:
            return None
        return st.st_size, st.st_mtime_ns

    # --- discovery -------------------------------------------------------------------------------------------------------
    @staticmethod
    def _entries(path) -> list:
        try:
            with os.scandir(path) as it:
                return sorted(it, key=lambda e: e.name)
        except OSError:
            return []

    @staticmethod
    def _real_dir(entry) -> bool:
        try:
            return entry.is_dir(follow_symlinks=False) and not entry.is_junction()
        except OSError:
            return False

    @staticmethod
    def _real_file(entry) -> bool:
        try:
            return entry.is_file(follow_symlinks=False)
        except OSError:
            return False

    def discover(self) -> list[Source]:
        """Exactly the three globs; nothing else is listed or opened. Sorted for a stable order."""
        found, self._listing = self._discover()
        return found

    def _discover(self) -> tuple[list[Source], dict]:
        """discover() without touching the skip cache's listing (A3c: the start pass lists too, between poll slices)."""
        found, listing = self._list_base(self.root, None)
        extra = sorted(self.extra_roots(), key=lambda r: r.key) if self.extra_roots is not None else []
        for key in [k for k in self._extra_cache if k not in {r.key for r in extra}]:
            del self._extra_cache[key]
        for root in extra:
            more, more_listing = self._extra_listing(root)
            found += more
            listing.update(more_listing)
        return sorted(found, key=lambda s: s.uid), listing

    def _extra_listing(self, root: Root) -> tuple[list, dict]:
        """A3d (the idle budget with up to 256 roots, review R2): an extra root is listed again on every pass while it
        changed in the last EXTRA_ACTIVE_S, else at most every EXTRA_IDLE_S (its last listing is reused meanwhile, so a
        resumed idle session is seen within that time). Every open still re-checks the root's folder chain."""
        now = self.mono()
        cached = self._extra_cache.get(root.key)
        touches = self.root_touched(root.key) if self.root_touched is not None else 0
        if cached is not None and now < cached[0] and cached[4] == touches:
            return cached[2], cached[3]
        if not _fileio.chain_ok(root.chain) or not _fileio.chain_ok((root.path / "projects",)):
            self.stats.roots_refused += 1  # a link or junction above it, or at its projects folder (review R1)
            self._extra_cache.pop(root.key, None)
            return [], {}
        found, listing = self._list_base(root.path, root)
        # the first listing is not a change (a new session's registry child is live and touches the root), unless a file
        # in it was written lately (review L1: a collector restart in the middle of a turn)
        if cached is None:
            recent = time.time_ns() - int(EXTRA_ACTIVE_S * 1e9)
            changed = now if any(stamp[0] and stamp[0][1] >= recent for stamp in listing.values()) else -1e18
        else:
            changed = now if cached[3] != listing else cached[1]
        due = now if now - changed < EXTRA_ACTIVE_S else now + EXTRA_IDLE_S
        self._extra_cache[root.key] = (due, changed, found, listing, touches)
        self.stats.root_listings += 1
        return found, listing

    def _list_base(self, base: Path, root: Root | None) -> tuple[list, dict]:
        """The three globs under one .claude folder (the main one, or an extra root's)."""
        found: list[Source] = []
        listing: dict[str, tuple] = {}
        for project in self._entries(base / "projects"):
            if not _PROJECT_RX.match(project.name) or not self._real_dir(project):
                continue
            for child in self._entries(project.path):
                main = _MAIN_RX.match(child.name)
                if main and self._real_file(child):
                    src = Source(f"projects/{project.name}/{child.name}", Path(child.path), "main", main.group(1),
                                 root=root)
                    found.append(src)
                    listing[src.uid] = (self._stamp_of(child), "main")  # no meta.json
                elif _SESSION_RX.match(child.name) and self._real_dir(child):
                    # list only subagents/ below a session folder: never tool-results/ and friends
                    subagents = os.path.join(child.path, "subagents")
                    if root is not None and not _fileio.chain_ok((subagents,)):  # A3d review R1: never followed
                        continue
                    entries = self._entries(subagents)
                    by_name = {sub.name: sub for sub in entries}
                    for sub in entries:
                        match = _SUB_RX.match(sub.name)
                        if match and self._real_file(sub):
                            src = Source(f"projects/{project.name}/{child.name}/subagents/{sub.name}",
                                         Path(sub.path), "sub", child.name, match.group(1), root=root)
                            found.append(src)
                            meta = by_name.get(f"agent-{match.group(1)}.meta.json")
                            listing[src.uid] = (self._stamp_of(sub),
                                                self._stamp_of(meta) if meta is not None else "absent")
        return found, listing

    # --- A3c: the start pass (folder-name suggestions for transcripts read before this start) -----------------------------
    def scan_heads(self, max_bytes: int = None):
        """Yield once per main transcript in scope (True when a cwd was found): read at most `max_bytes` from its start
        (the same discovery, scope check, link refusal and DELETE-sharing open as a poll; no cursor, no event, nothing
        stored), take the first COMPLETE line that holds a string `cwd`, and pass it to `suggest` with its project hash.
        Files already read are not re-read by the poll, so without this their projects would never get a suggestion.
        Subagent transcripts are skipped: a subagent works in its session's folder, which the main transcript names."""
        if self.suggest is None:
            return
        limit = HEAD_SCAN_BYTES if max_bytes is None else max_bytes
        found, listing = self._discover()
        # oldest first, so the newest projects are noted last and survive the book's oldest-out cap (review R7)
        mains = sorted((s for s in found if s.kind == "main"),
                       key=lambda s: ((listing.get(s.uid) or (None,))[0] or (0, 0))[1])
        for source in mains:
            try:
                with self._open_src(source.rel, source.path, source.root) as handle:
                    head = handle.read(limit)
            except OSError as error:
                self.stats.read_errors += 1
                log.warning("read error: %s", type(error).__name__)
                yield False
                continue
            self.stats.head_scanned += 1
            cwd = _first_cwd(head, complete=len(head) < limit)
            del head
            if cwd is None:
                self.stats.head_no_cwd += 1
                yield False
                continue
            self._project(cwd, count=False, root=source.root)
            yield True

    # --- polling ---------------------------------------------------------------------------------------------------------
    def poll(self, get_cursor, *, force_flush: bool = False):
        """Yield Batch(events, cursor) objects. The caller stores each batch atomically (store.append(events, cursor))
        and may stop at any point: the next poll resumes from the last stored cursor. get_cursor(cursor_id) -> Cursor|None."""
        if self.on_step is not None:
            self.on_step("discover")
        sources = self.discover()
        if self.on_step is not None:
            self.on_step("file")
        self._forget_gone()
        titles = bool(self.titles())
        if titles != self._titles_seen:  # hand checks: the opt-in changed: an unchanged subagent's title comes (or goes)
            if self._titles_seen is not None:
                self._seen.clear()
                self._sub_titled.clear()
            self._titles_seen = titles
        if self.between_files is not None and self.between_files():
            yield PAUSE  # 5.2 HL fix round: after the listing too (it can be long), before the first file
        for source in sources:
            self.stats.files_seen += 1
            stamp = self._listing.get(source.uid)
            usable = stamp is not None and stamp[0] is not None and stamp[1] is not None
            if usable and not force_flush and self._seen.get(source.uid) == stamp:
                self.stats.skipped_files += 1
                continue
            self._seen.pop(source.uid, None)
            if self.between_files is not None and self.between_files():
                yield PAUSE  # 5.2 HL: the consumer runs its queued commands here (no file is open, nothing half-read)
            try:
                settled = yield from self._poll_source(source, get_cursor, force_flush)
                # reached only when the consumer stored every batch and asked for more; nothing pending may wait for time
                if settled and usable:
                    self._seen[source.uid] = stamp
            except OSError as error:
                self.stats.read_errors += 1
                log.warning("read error: %s", type(error).__name__)
            except Exception as error:  # a bug must not stop the other files
                self.stats.record_errors[type(error).__name__] += 1
                log.warning("source error: %s", type(error).__name__)

    def _forget_gone(self) -> None:
        """A3d: a root (or a file) that disappeared leaves nothing behind in memory; its cursors stay in the store."""
        live = self._listing
        for cache in (self._seen, self._agent_ids, self._sub_titled):
            for uid in [u for u in cache if u not in live]:
                del cache[uid]
        self._tails_checked.intersection_update(live)  # 5.2 FX4
        for uid in [u for u in self._meta_cache if u[:-len(".meta.json")] + ".jsonl" not in live]:
            del self._meta_cache[uid]

    def _open(self, rel: str, path, root: Root | None = None):
        if scope_kind(rel) is None:  # defence in depth: discover() already guarantees this
            self.stats.scope_violations += 1
            raise PermissionError("outside the read scope")
        if root is not None and not _fileio.chain_ok((*root.chain, *_between(root.path, rel))):
            # A3d: a link or junction planted anywhere above the file since discovery (the root's chain, and the folders
            # from its .claude down to the file: projects, the project, the session, subagents)
            self.stats.scope_violations += 1
            raise PermissionError("the root is no longer a plain folder chain")
        _fileio.lstat_file(path)  # refuses links and non-files
        return _fileio.open_shared_read(path)

    def _open_src(self, rel: str, path, root):
        """_open, with the root only when there is one (subclasses and spies keep the two-argument form)."""
        return self._open(rel, path) if root is None else self._open(rel, path, root)

    def cursor_id(self, src: Source) -> str:
        """A key that never rotates (a wipe does not re-read files). The main root's ids are unchanged from before A3d; an
        extra root's include its key, so the same relative path in two sessions never shares a cursor."""
        if src.root is None:
            return self.salt.cursor_id(f"{SOURCE_KIND}:{src.rel}")
        return self.salt.cursor_id(f"{SOURCE_KIND}:{src.root.key}:{src.rel}")

    def _poll_source(self, src: Source, get_cursor, force_flush: bool):
        cursor_id = self.cursor_id(src)
        cur = get_cursor(cursor_id)
        before = _fileio.lstat_file(src.path)
        index = f"{before.st_dev}:{before.st_ino}"
        state = _FileState.from_extra(cur.extra) if cur else _FileState()
        meta = self._read_meta(src) if src.kind == "sub" else None
        state.file_mtime_ns = before.st_mtime_ns
        changed = (cur is None or cur.size != before.st_size or cur.mtime_ns != before.st_mtime_ns
                   or cur.file_index != index)
        if not changed and _tail_due(cur, src.uid, self._tails_checked):
            changed = True  # 5.2 FX4: read on from the offset once (an old cursor's gap, or a partial last line: no event)
        if not changed:
            self.stats.unchanged_files += 1
            events = self._finish(src, cursor_id, state, meta, force_flush)
            if events or state.to_extra() != cur.extra:
                yield Batch(events, replace(cur, extra=state.to_extra()))
            return not state.pending and not state.waiting
        self.stats.files_read += 1
        offset = None
        while True:
            # one window: open, read up to a batch, CLOSE. No handle is held while the consumer works on the batch (a handle
            # held across a yield blocks renaming or deleting the session folder).
            window = self._read_window(src, index, state, cur if offset is None else None, offset)
            events = self._process_lines(window.lines, src, state, cursor_id)
            events += (self._finish(src, cursor_id, state, meta, force_flush) if window.eof
                       else self._flush(src, cursor_id, state, meta, force=False))
            head_len = min(window.committed, len(window.head))
            yield Batch(events, Cursor(cursor_id, SOURCE_KIND, index, window_size(window, before), before.st_mtime_ns,
                                       head_hash(window.head[:head_len]), head_len, window.committed, state.to_extra()))
            if window.eof:
                if window.committed < before.st_size:  # 5.2 FX4: a held-back partial line waits (not read again here)
                    self._tails_checked.add(src.uid)
                return not state.pending and not state.waiting  # settled: nothing waits for time
            offset = window.committed

    def _read_window(self, src: Source, index: str, state: _FileState, cur: Cursor | None, offset: int | None) -> _Window:
        # Antigravity borrows this reader with its own Source and _open (no extra roots, no _open_src)
        root = getattr(src, "root", None)
        with (self._open(src.rel, src.path) if root is None else self._open(src.rel, src.path, root)) as handle:
            opened = os.fstat(handle.fileno())
            if f"{opened.st_dev}:{opened.st_ino}" != index:  # the path now names another file than the one we looked at
                raise PermissionError("the file changed while it was being opened")
            head = handle.read(HEAD_BYTES)
            if cur is not None:
                # a new file index, a file shorter than what was read (so len(head) >= head_len below), or other first bytes
                if (cur.file_index != index or opened.st_size < cur.offset
                        or head_hash(head[:cur.head_len]) != cur.head_hash):
                    self.stats.cursor_resets += 1
                    state.reset()
                    offset = 0
                else:
                    offset = cur.offset
            elif offset is None:  # a file seen for the first time
                offset = 0
            committed = offset
            handle.seek(offset)
            buf = bytearray()
            lines: list[bytes] = []
            line_bytes = 0
            while True:
                chunk = handle.read(self.chunk_size)
                if not chunk:
                    return _Window(lines, committed, head, True)  # a partial last line stays in buf: NOT consumed
                start = 0
                while start <= len(chunk):
                    newline = chunk.find(b"\n", start)
                    if newline < 0:
                        piece = chunk[start:]
                        if state.skipping:
                            committed += len(piece)
                        else:
                            buf += piece
                            if len(buf) > self.max_line_bytes:  # stop buffering: skip the rest of this line by streaming
                                self.stats.oversized_lines += 1
                                state.skipping = True
                                committed += len(buf)
                                buf.clear()
                        break
                    piece = chunk[start:newline]
                    start = newline + 1
                    if state.skipping:
                        state.skipping = False
                        committed += len(piece) + 1
                        continue
                    buf += piece
                    committed += len(buf) + 1
                    if len(buf) > self.max_line_bytes:
                        self.stats.oversized_lines += 1
                    else:
                        lines.append(bytes(buf))
                        line_bytes += len(buf)
                    buf.clear()
                    if len(lines) >= self.batch_lines or line_bytes >= self.batch_bytes:
                        return _Window(lines, committed, head, False)  # the rest of this chunk is re-read by the next window

    # --- flushing run.started / run.ended ----------------------------------------------------------------------------------
    def _finish(self, src, cursor_id, state, meta, force) -> list:
        events = self._flush(src, cursor_id, state, meta, force)
        if src.kind == "sub" and meta and state.started:
            run = self._run(src, state.started[0][len(SUB_PREFIX):], "path")
            events += self._sub_title(src, run, cursor_id, state, meta)
            state.waiting = False
            if meta.get("finished") is True and self._sub_end_due(state):
                if state.ended and not (self._meta_rewritten(state, meta) or self._quiet(state)):  # a later end
                    state.waiting = True  # looked at again on the next poll, even unchanged
                    return events
                # one key per finish; a re-read of the same lines gives the same key. No transcript time at all: one fixed
                # key, so a reset or a wipe never adds another (second review)
                ts = state.last_ts or to_ts(self.clock())
                key = f"{run.run_id}:end:{state.last_ts or 'none'}"
                data = {"outcome": "unknown", "exit_reason": "finished"}
                events.append(self._build("run.ended", run, key, key, ts, data, 0, cursor_id))
                state.ended, state.end_ts, state.end_meta = True, state.last_ts or "", meta.get("mtime_ns")
        return events

    @staticmethod
    def _sub_end_due(state: _FileState) -> bool:
        """Hand checks (a resumed subagent): with meta.json saying finished, the FIRST end is due at once (as before); a
        LATER one only when the subagent wrote something after the last end (its transcript time moved on): it was resumed
        (SendMessage) and finished again, and it waits for meta.json's rewrite or for quiet. A first read that lands
        mid-resume (the collector's first run, a wipe) ends the run at its newest time then, an end OLDER than any hook
        "working" after it, and the resume's own finish ends it again. A cursor from before 1.5.0 knows only that it
        ended, not when: it ends once more at the newest time (harmless: the same `ended` again, once), which is what
        repairs the subagents resumed before this fix."""
        if not state.ended:
            return True
        return state.end_ts is None or (state.last_ts or "") > state.end_ts

    @staticmethod
    def _meta_rewritten(state: _FileState, meta: dict) -> bool:
        """meta.json was written after the latest end, and at or after the transcript's last write (a finish writes it
        last): its mtime moved past the one kept at the end (none kept: a first end, or a cursor from before)."""
        written, last_write = meta.get("mtime_ns"), state.file_mtime_ns
        if written is None or last_write is None:
            return False
        if state.end_meta is not None and written <= state.end_meta:
            return False
        return written >= last_write - META_SLACK_NS

    def _quiet(self, state: _FileState) -> bool:
        """The transcript file has not changed for SUB_QUIET_S: the age of its mtime on the collector's clock. An mtime far
        in the future (FUTURE_SLACK_S) or unknown counts as quiet."""
        if state.file_mtime_ns is None:
            return True
        age = self.clock().timestamp() - state.file_mtime_ns / 1e9
        return age < -FUTURE_SLACK_S or age >= self.sub_quiet_s

    def _sub_title(self, src: Source, run: _Run, cursor_id: str, state: _FileState, meta: dict) -> list:
        """Hand checks, titles opt-in ON only: the subagent's task description (meta.json) as one run.title, keyed by the
        run and a SALTED hash of the title (never the text), yielded once per process for the same title."""
        title = meta.get("title")
        if not title or not self.titles():
            return []
        key = f"{run.run_id}:{SUB_TITLE_SOURCE}:{self.salt.hash(title)}"
        if self._sub_titled.get(src.uid) == key:
            return []
        self._sub_titled[src.uid] = key
        self.stats.titles_kept += 1
        ts = state.last_ts or to_ts(self.clock())
        return [self._build("run.title", run, key, key, ts, {"title": title, "title_source": SUB_TITLE_SOURCE},
                            meta.get("title_hits", 0), cursor_id)]

    def _flush(self, src, cursor_id, state, meta, force) -> list:
        """Emit run.started for runs that are ready: the harness shape hash (from api-request) or a model has arrived, or
        the grace period passed, or the caller forces it. Until then the run waits in the cursor's extra. A run started
        before its model or shape hash was known is kept as a gap; when they arrive the same run.started is emitted again,
        and the store fills the null fields of the stored one (once each; it never overwrites a value)."""
        out = []
        now = self.clock().timestamp()
        for key, pend in list(state.pending.items()):
            ready = (force or pend.get("shape") or pend.get("model") or (src.kind == "sub" and meta)
                     or now - pend.get("seen", now) >= self.pending_grace_s)
            if not ready:
                continue
            out.append(self._run_started(src, cursor_id, pend, meta))
            state.started.append(key)
            del state.pending[key]
            if not (pend.get("model") and pend.get("shape")):
                pend["sent"] = [bool(pend.get("model")), bool(pend.get("shape"))]
                state.gaps[key] = pend
        for key, pend in list(state.gaps.items()):
            if (pend.get("model") and not pend["sent"][0]) or (pend.get("shape") and not pend["sent"][1]):
                out.append(self._run_started(src, cursor_id, pend, meta))
                pend["sent"] = [bool(pend.get("model")), bool(pend.get("shape"))]
            if all(pend["sent"]):
                del state.gaps[key]
        return out

    def _run_started(self, src, cursor_id, pend, meta) -> dict:
        run = self._run(src, pend.get("sid"), pend.get("attr", "path"))
        h0 = self.sanitizer.hits
        m = meta or {}
        data = {
            "session_id": run.session_id, "agent_id": run.agent_id, "transcript": cursor_id,
            "project_label": pend.get("cwd"), "branch": pend.get("branch"),
            "model": pend.get("model") or m.get("model"), "effort": pend.get("effort"),
            "harness_shape_hash": pend.get("shape"), "controllable": [],
            "spawn_depth": m.get("spawn_depth"), "parent_tool_use_id": m.get("tool_use_id"),
            "agent_type": m.get("agent_type"),
        }
        if run.link == "subagent":
            self.stats.subagent_links += 1
        return self._build("run.started", run, run.run_id, run.run_id, pend["ts"], data, self.sanitizer.hits - h0, cursor_id,
                           pend.get("version"), pend.get("entrypoint"))

    # --- runs and events -----------------------------------------------------------------------------------------------------
    def _run(self, src: Source, session: str | None, attribution: str) -> _Run:
        """The run a record belongs to. `session` is the record's own sessionId when it has a valid one (attribution
        "record"); otherwise the file stem or session folder is used (attribution "path"), a weaker claim."""
        session = session or src.session_hint
        kind = src.agent_kind
        if src.kind == "sub":
            if src.uid not in self._agent_ids:
                self._agent_ids[src.uid] = self.sanitizer.ident(src.agent_id, schema.ID_RX, "agent_id")
            parent = schema.make_run_id(kind, session)
            return _Run(schema.make_run_id(kind, session, src.agent_id), parent, parent, "subagent",
                        self._uuid_or_none(session), self._agent_ids[src.uid], attribution, kind)
        run_id = schema.make_run_id(kind, session)
        return _Run(run_id, None, run_id, None, self._uuid_or_none(session), None, attribution, kind)

    @staticmethod
    def _uuid_or_none(value) -> str | None:
        return value.lower() if isinstance(value, str) and schema.UUID_RX.fullmatch(value.lower()) else None

    def _build(self, etype, run: _Run, key, native_id, ts, data, hits, cursor_id, version=None, entrypoint=None) -> dict:
        level = schema.TITLE_LEVEL if data.get("title") is not None else "none"  # a title only while the opt-in is on
        event = schema.build_event(
            etype, agent_kind=run.kind, native_key=key, native_id=native_id, ts=ts, observed_ts=to_ts(self.clock()),
            run_id=run.run_id, data={k: v for k, v in data.items() if v is not None}, source_kind=SOURCE_KIND,
            adapter_version=ADAPTER_VERSION, attribution=run.attribution, parent_run_id=run.parent_id,
            root_run_id=run.root_id, link=run.link, cursor=cursor_id, agent_version=version, entrypoint=entrypoint,
            redaction_version=REDACTION_VERSION, hits=hits, content_level=level)
        self.stats.events[etype] += 1
        return event

    def _ts(self, rec: dict, state: _FileState) -> str | None:
        raw = rec.get("timestamp")
        if isinstance(raw, str) and len(raw) <= 40:
            try:
                moment = datetime.fromisoformat(raw)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                ts = to_ts(moment)
                if MIN_TS <= ts <= MAX_TS:
                    state.last_ts = max(state.last_ts or ts, ts)
                    return ts
            except (ValueError, OverflowError):
                pass
        self.stats.bad_ts += 1
        return state.last_ts

    # --- records -----------------------------------------------------------------------------------------------------------------
    def _process_lines(self, lines: list[bytes], src: Source, state: _FileState, cursor_id: str) -> list:
        events: list[dict] = []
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
                built = self._record(rec, src, state)
                hits = self.sanitizer.hits - h0
                for etype, run, key, ts, data, version, entrypoint in built:
                    raw, native_id = key if isinstance(key, Key) else (key, key)
                    events.append(self._build(etype, run, raw, native_id, ts, data, hits, cursor_id, version, entrypoint))
            except Exception as error:  # one bad record never stops the file; log the TYPE only
                self.stats.record_errors[type(error).__name__] += 1
                log.warning("record error: %s", type(error).__name__)
        return events

    def _record(self, rec: dict, src: Source, state: _FileState) -> list[tuple]:
        """One record -> a list of (type, run, native key, ts, data, agent version, entrypoint) tuples. Drops all else."""
        rtype = rec.get("type")
        kind = rtype if isinstance(rtype, str) and rtype in KNOWN_TYPES else "unknown"
        self.stats.records[kind] += 1
        if kind == "unknown":
            self.stats.unknown_records += 1
            named = isinstance(rtype, str) and UNKNOWN_TYPE_RX.fullmatch(rtype)
            self.stats.unknown_types[rtype if named else "unnamed"] += 1
            return []
        if kind in TITLE_TYPES and self.titles():
            return self._title(rec, kind, src, state)
        if kind == "queue-operation":  # 5.2 BG: an enqueued completion notice ends a background item (nothing else read)
            ended = self._queue_notice(rec, src, state)
            if ended is not None:
                return ended
        if kind == "attachment":  # 5.2 BG fix round 2: a notice that arrived mid-turn (a queued_command attachment)
            ended = self._attachment_notice(rec, src, state)
            if ended is not None:
                return ended
        if kind in IGNORED_TYPES:
            self.stats.ignored_records += 1
            return []
        self.stats.dropped_fields += _count(rec, ALLOWED_BY_TYPE[kind])
        ts = self._ts(rec, state)
        if ts is None:
            return []
        san = self.sanitizer
        run_session = self._uuid_or_none(rec.get("sessionId"))  # the record's own claim, when it has one
        attribution = "record" if run_session else "path"
        run = self._run(src, run_session, attribution)
        session = run_session or src.session_hint
        key = (SUB_PREFIX + session) if src.kind == "sub" else session
        version = san.text(rec.get("version"), schema.VERSION_RX, "agent.version")
        entry = san.enum(rec.get("entrypoint"), schema.ENTRYPOINT, "agent.entrypoint")
        pend = self._note_run(state, key, session, attribution, ts, rec, version, entry, src.root)
        uuid_ = self._key(rec.get("uuid"))
        out: list[tuple] = []
        ctx = (run, ts, version, entry)
        if kind == "assistant":
            self._assistant(rec, uuid_, ctx, pend, out)
            self._background(kind, rec, state, ctx, out)  # 5.2 BG
        elif kind == "user":
            self._user(rec, uuid_, ctx, out)
            self._background(kind, rec, state, ctx, out)  # 5.2 BG
        elif kind == "system":
            self._system(rec, uuid_, ctx, out)
        else:  # api-request
            shape = rec.get("shapeHash")
            # a valid hash on a run that already started is not drift (S10: that miscount was 3938 "other" in the A2 smoke
            # run; the real shapeHash is always 64 lower-case hex, which HEX_RX accepts)
            if isinstance(shape, str) and schema.HEX_RX.fullmatch(shape.lower()):
                if pend is not None:
                    pend["shape"] = shape.lower()
            elif shape is not None:
                san.count_other("harness_shape_hash")
        return out

    def _title(self, rec: dict, kind: str, src: Source, state: _FileState) -> list[tuple]:
        """A3b, titles opt-in ON only: a custom-title / agent-name / ai-title (A8) line -> one run.title with that line's title field and
        nothing else from it. Keyed by the run, the source, the line's time (or the time before it) and a SALTED hash of
        the title, so a re-read adds nothing and a rename back to an earlier title is still a new observation."""
        self.stats.dropped_fields += _count(rec, COMMON | {TITLE_TYPES[kind]})
        title, hits = projects.clean_title(rec.get(TITLE_TYPES[kind]))
        self.sanitizer.hits += hits
        if title is None:
            self.stats.ignored_records += 1
            return []
        raw_ts = rec.get("timestamp")
        ts = self._ts(rec, state) if raw_ts is not None else state.last_ts
        when = ts or "start"
        ts = ts or to_ts(self.clock())
        session = self._uuid_or_none(rec.get("sessionId"))
        run = self._run(src, session, "record" if session else "path")
        key = f"{run.run_id}:{kind}:{when}:{self.salt.hash(title)}"
        self.stats.titles_kept += 1
        return [("run.title", run, Key(key, key), ts, {"title": title, "title_source": kind}, None, None)]

    def _key(self, value) -> Key | None:
        raw, reduced = self.sanitizer.key(value, schema.ID_RX, "native_id")
        return Key(raw, reduced) if raw else None

    def _note_run(self, state: _FileState, key: str, sid: str, attr: str, ts: str, rec: dict, version, entry,
                  root: Root | None = None) -> dict | None:
        """Start tracking a run that has not emitted run.started yet; later records fill in what only they carry."""
        if key in state.started:
            return state.gaps.get(key)  # started without a model or shape hash: those may still arrive
        pend = state.pending.get(key)
        if pend is None:
            pend = state.pending[key] = {
                "sid": sid, "attr": attr, "ts": ts, "seen": self.clock().timestamp(),
                "cwd": self._project(rec.get("cwd"), root=root),
                "branch": self.sanitizer.hashed(rec.get("gitBranch")), "version": version, "entrypoint": entry,
                "model": None, "shape": None, "effort": None, "cwd_tried": rec.get("cwd") is not None}
        elif pend.get("cwd") is None and not pend.get("cwd_tried") and rec.get("cwd") is not None:
            # (display fix round, review R3) a session noted first from a record without a cwd (a forked transcript's
            # first lines, an api-request) takes the first cwd that arrives before its run.started is sent; tried once
            # (second review L2), so an unusable or VM cwd is counted once, not once per record
            pend["cwd_tried"] = True
            pend["cwd"] = self._project(rec.get("cwd"), root=root)
        return pend

    def _project(self, cwd, *, count: bool = True, root: Root | None = None) -> str | None:
        """A3b: the salted hash of the cwd's project (projects.project_key: canonical, a side-session worktree folded to its
        project root). The cwd is never stored, opened or logged; neither is the worktree name. A3c: the cwd text also
        goes to `suggest` (memory only). `count`: False for the start pass (no run.started is built from it).
        A3d: under a root with host_paths_only (an agent-mode session), a cwd that is not a host (Windows) path is the
        agent-mode VM's own folder: no project and no suggestion, rather than a wrong one."""
        if cwd is None:
            return None
        if root is not None and root.host_paths_only and not projects.host_path(cwd):
            self.stats.project_vm += count
            return None
        repo = projects.launch_repo_path(cwd, self.launch_fold)  # wi-p: a MissionControl worktree -> its launch repo
        # (wi-q: or a loop's work folder -> the loop repo)
        launched = repo is not cwd
        key, folded = projects.project_key_info(repo)
        if key is None:
            self.stats.project_unusable += count
            return None
        self.stats.project_folded += folded and count
        self.stats.project_launch_folded += launched and count
        self.stats.project_loop_folded += bool(launched and projects.loop_run_of(cwd, self.launch_fold)) and count  # wi-q
        cwd = repo  # the suggestion is the launch repo's folder name, never the worktree's
        project_hash = self.salt.hash(key)
        if self.suggest is not None:
            self.suggest(project_hash, cwd)
        return project_hash

    def _assistant(self, rec, uuid_, ctx, pend, out) -> None:
        san = self.sanitizer
        run, ts, version, entry = ctx
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        self.stats.dropped_fields += _count(msg, ALLOWED_MESSAGE, IGNORED_MESSAGE)
        message_id = self._key(msg.get("id"))
        synthetic = msg.get("model") == "<synthetic>"  # the client's own placeholder messages: no real usage
        model = None if synthetic else san.text(msg.get("model"), schema.MODEL_RX, "model")
        api_error = rec.get("isApiErrorMessage") is True
        if pend is not None and model and model != schema.OTHER:
            pend["model"] = pend["model"] or model
        if pend is not None and pend.get("effort") is None:
            pend["effort"] = san.enum(rec.get("effort"), schema.EFFORT, "effort")
        stop = msg.get("stop_reason")
        if isinstance(stop, str) and stop != "tool_use":
            turn_key = message_id or uuid_  # one API response is split over several records: dedupe on message.id
            if turn_key:
                out.append(("turn.ended", run, turn_key, ts, {"stop_reason": san.enum(stop, schema.STOP_REASON, "stop_reason")}, version, entry))
            else:
                self.stats.no_native_key += 1
        usage = msg.get("usage")
        if isinstance(usage, dict) and not api_error:
            self.stats.dropped_fields += _count(usage, ALLOWED_USAGE, IGNORED_USAGE)
            if synthetic:
                self.stats.synthetic_skipped += 1
            else:
                self._usage(rec, usage, message_id, model, ctx, out)
        content = msg.get("content")
        for block in (content[:MAX_BLOCKS] if isinstance(content, list) else ()):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_id = self._key(block.get("id"))
                name = san.name_or_hash(block.get("name"), schema.BUILTIN_TOOLS, "tool")  # a custom tool name is only ever a hash
                if tool_id and name:
                    data = {"tool_use_id": tool_id.id, "tool": name}
                    tool_input = block.get("input")
                    if name == "Bash" and isinstance(tool_input, dict) and is_label_command(tool_input.get("command")):
                        data["label_call"] = True  # 5.2 TL fix round 2: the session's own turn label (a fixed bool)
                    out.append(("tool.started", run, tool_id, ts, data, version, entry))
                else:
                    self.stats.no_native_key += 1
        if api_error:
            self._error(rec, uuid_, ctx, out, kind_status=rec.get("apiErrorStatus"), fatal=True)

    def _usage(self, rec, usage, message_id, model, ctx, out) -> None:
        san = self.sanitizer
        run, ts, version, entry = ctx
        counts = {k: san.integer(usage.get(src)) for k, src in (
            ("input", "input_tokens"), ("output", "output_tokens"),
            ("cache_write", "cache_creation_input_tokens"), ("cache_read", "cache_read_input_tokens"))}
        if not message_id or model is None or (counts["input"] is None and counts["output"] is None):
            self.stats.usage_unreadable += 1
            return
        # A6: the 1-hour share of the cache writes (usage.cache_creation.ephemeral_1h_input_tokens), priced higher than
        # the 5-minute share; only kept when it is a valid count no larger than the total
        split = usage.get("cache_creation")
        one_hour = san.integer(split.get("ephemeral_1h_input_tokens")) if isinstance(split, dict) else None
        if one_hour is not None and one_hour <= (counts["cache_write"] or 0):
            counts["cache_write_1h"] = one_hour
        data = {"model": model, **{k: v or 0 for k, v in counts.items()},
                "native_request_id": san.ident(rec.get("requestId"), schema.ID_RX, "native_request_id"),
                "cost_basis": "unknown",  # prices arrive in step A6
                # the default at ingest (A3d: the enterprise install is API-billed); readers apply prices.billing_for(kind)
                "billing": "api" if run.kind == schema.AGENT_KIND_3P else "subscription"}
        # A6 (review S7): the request type; a non-standard one (fast mode, a priority tier, a regional endpoint) is priced
        # "unknown", never at the standard rate. Absent stays absent.
        for key, allowed in (("speed", schema.SPEED), ("service_tier", schema.SERVICE_TIER),
                             ("inference_geo", schema.INFERENCE_GEO)):
            value = san.enum(usage.get(key), allowed, key)
            if value is not None:
                data[key] = value
        out.append(("usage", run, message_id, ts, data, version, entry))

    def _user(self, rec, uuid_, ctx, out) -> None:
        san = self.sanitizer
        run, ts, version, entry = ctx
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        self.stats.dropped_fields += _count(msg, {"role", "content"}, IGNORED_MESSAGE | {"id"})
        content = msg.get("content")
        results = [b for b in (content[:MAX_BLOCKS] if isinstance(content, list) else ())
                   if isinstance(b, dict) and b.get("type") == "tool_result"]
        use_result = rec.get("toolUseResult")
        interrupted = san.flag(use_result.get("interrupted")) if isinstance(use_result, dict) and len(results) == 1 else None
        denial = san.enum(rec.get("toolDenialKind"), schema.DENIAL_KIND, "denial_kind")
        only_id = None
        for block in results:
            tool_id = self._key(block.get("tool_use_id"))
            if not tool_id:
                self.stats.no_native_key += 1
                continue
            only_id = tool_id.id if len(results) == 1 else None
            ok = block.get("is_error") is not True
            error_kind = None
            if not ok:
                error_kind = "denied" if denial else ("interrupted" if interrupted else "failed")
            elif interrupted:
                error_kind = "interrupted"
            data = {"tool_use_id": tool_id.id, "ok": ok, "interrupted": interrupted, "error_kind": error_kind}
            out.append(("tool.ended", run, tool_id, ts, data, version, entry))
        decision = rec.get("permissionDecision")
        if isinstance(decision, dict):
            self.stats.dropped_fields += _count(decision, ALLOWED_PERMISSION)
            if not uuid_:
                self.stats.no_native_key += 1
                return
            data = {
                "tool_use_id": only_id, "decision": san.enum(decision.get("decision") or "other", schema.DECISION, "decision"),
                "source": san.enum(decision.get("source"), schema.PERMISSION_SOURCE, "source"),
                "scope": san.enum(decision.get("grantScope"), schema.GRANT_SCOPE, "scope"),
                "reason_type": san.enum(decision.get("reasonType"), schema.REASON_TYPE, "reason_type"),
                "rule_source": san.enum(decision.get("ruleSource"), schema.RULE_SOURCE, "rule_source"),
                "reason_code": san.enum(decision.get("reasonCode"), schema.REASON_CODE, "reason_code"), "denial_kind": denial,
            }
            out.append(("approval.decided", run, uuid_, ts, data, version, entry))

    def _system(self, rec, uuid_, ctx, out) -> None:
        if rec.get("subtype") != "api_error":
            self.stats.ignored_records += 1
            return
        error = rec.get("error")
        status = rec.get("apiErrorStatus")
        if status is None and isinstance(error, dict):
            status = error.get("status")
        self._error(rec, uuid_, ctx, out, kind_status=status, fatal=None)

    def _error(self, rec, uuid_, ctx, out, *, kind_status, fatal) -> None:
        san = self.sanitizer
        run, ts, version, entry = ctx
        if not uuid_:
            self.stats.no_native_key += 1
            return
        attempt = san.integer(rec.get("retryAttempt"), 0, 1000)
        max_attempts = san.integer(rec.get("maxRetries"), 0, 1000)
        if fatal is None and attempt is not None and max_attempts is not None:
            fatal = attempt >= max_attempts
        data = {"kind": "api", "status": san.integer(kind_status, 100, 599), "attempt": attempt,
                "max_attempts": max_attempts, "retry_in_ms": san.integer(rec.get("retryInMs"), 0, 10 ** 12), "fatal": fatal}
        out.append(("error", run, uuid_, ts, data, version, entry))

    # --- 5.2 BG: background work ----------------------------------------------------------------------------------------------
    def _bg_key(self, what: str, raw: str) -> str:
        """An opaque key for a call's tool_use_id or a task's id: the cursor key's HMAC (it never rotates, so a start
        and its end pair across a wipe), never the id."""
        return self.salt.cursor_id(f"{SOURCE_KIND}:bg:{what}:{raw}")

    def _background(self, kind: str, rec: dict, state: _FileState, ctx, out: list) -> None:
        """A record's part in the background items: a call that starts one (or may), a result that says it went to the
        background (or failed to start), a stop, a completion notice. Reads only the fields named in the BG notes."""
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = msg.get("content")
        blocks = [b for b in (content[:MAX_BLOCKS] if isinstance(content, list) else ()) if isinstance(b, dict)]
        if kind == "assistant":
            # 5.2 SL: which trusted checkout the record's cwd is in (a fixed word or None; the cwd is never kept)
            self._where = test_scope.checkout_where(rec.get("cwd"), self.checkout_root)
            for block in blocks:
                if block.get("type") == "tool_use":
                    self._bg_call(block, state, ctx, out)
            return
        results = [b for b in blocks if b.get("type") == "tool_result"]
        use = rec.get("toolUseResult")
        for block in results:
            self._bg_result(block, use if isinstance(use, dict) and len(results) == 1 else None, state, ctx, out)
        texts = [content] if isinstance(content, str) else [b.get("text") for b in blocks if b.get("type") == "text"]
        self._bg_notices(texts, state, ctx, out)
        self._bg_wake_prompt(rec, blocks, content, state, ctx, out)  # 5.2 BW

    def _bg_call(self, block: dict, state: _FileState, ctx, out: list) -> None:
        name, tool_id = block.get("name"), block.get("id")
        if not isinstance(name, str) or not isinstance(tool_id, str) or not _BG_ID_RX.fullmatch(tool_id):
            return
        args = block.get("input") if isinstance(block.get("input"), dict) else {}
        if name in BG_COMMAND_TOOLS or name in BG_AGENT_TOOLS:
            item = self._bg_key("call", tool_id)
            label = classify_command(args.get("command")) if name in BG_COMMAND_TOOLS else AGENT_LABEL  # (dropped here)
            scope = classify_scope(args.get("command")) if label == TEST_LABEL else None  # (ETA fix round; dropped too)
            where = self._where if label == TEST_LABEL and scope != SCOPE_UNTIMED else None  # (5.2 SL)
            _bg_put(state.bg_cmds, item, label)
            if name in BG_COMMAND_TOOLS and isinstance(ctx[1], str) and schema.TS_RX.fullmatch(ctx[1]):
                _bg_put(state.bg_calls, item, [ctx[1], scope] + ([where] if where else []))
            if args.get("run_in_background") is True and item not in state.bg:
                self._bg_start(item, label, state, ctx, out, scope, where=where)
        elif name in (WAKEUP_TOOL, MONITOR_TOOL):
            self._bg_wait_call(name, args, self._bg_key("call", tool_id), state, ctx, out)
        elif name in BG_STOP_TOOLS:
            task = next((args[k] for k in BG_STOP_KEYS if isinstance(args.get(k), str)), None)
            item = state.bg_ids.get(self._bg_key("task", task)) if task and _BG_ID_RX.fullmatch(task) else None
            if item is not None and item in state.bg:
                self._bg_end(item, state, ctx, out, "stop")

    def _bg_wait_call(self, name: str, args: dict, item: str, state: _FileState, ctx, out: list) -> None:
        """5.2 BW: a ScheduleWakeup or Monitor call. A wake-up replaces the open one (stop true: ends it, starts none)."""
        if name == WAKEUP_TOOL:
            for old in [k for k, kind in state.bg_waits.items() if kind == WAIT_WAKEUP and k != item]:
                if old in state.bg:
                    self._bg_end(old, state, ctx, out, "stop" if args.get("stop") is True else "notice")
            if args.get("stop") is True:
                return
        if item in state.bg:
            return  # (a re-read of the same call)
        kind = WAIT_WAKEUP if name == WAKEUP_TOOL else WAIT_MONITOR
        _bg_put(state.bg_cmds, item, OTHER_LABEL)  # its result can still say it failed (or name the monitor's task)
        _bg_put(state.bg_waits, item, kind)
        self._bg_start(item, OTHER_LABEL, state, ctx, out, wait=(kind, wait_limit_s(name, args)))

    def _bg_wake_prompt(self, rec: dict, blocks: list, content, state: _FileState, ctx, out: list) -> None:
        """5.2 BW: a user record that is a prompt (text, no tool result, no completion notice, not a meta record) is the
        session's next turn: every open wake-up ends (it fired, or the user wrote). Only the record's shape is read."""
        if not any(kind == WAIT_WAKEUP for kind in state.bg_waits.values()) or rec.get("isMeta") is True:
            return
        if any(b.get("type") == "tool_result" for b in blocks):
            return
        texts = [content] if isinstance(content, str) else [b.get("text") for b in blocks if b.get("type") == "text"]
        texts = [t for t in texts if isinstance(t, str) and t.strip()]
        if not texts or any(BG_NOTICE in t for t in texts):
            return
        if rec.get("isCompactSummary") is True or all(t.lstrip().startswith(NOT_A_TURN) for t in texts):
            return  # (review) a compaction summary, a local command's output, an interrupt marker: no new turn
        for item in [k for k, kind in state.bg_waits.items() if kind == WAIT_WAKEUP]:
            if item in state.bg:
                self._bg_end(item, state, ctx, out, "notice")

    def _bg_result(self, block: dict, use: dict | None, state: _FileState, ctx, out: list) -> None:
        tool_id = block.get("tool_use_id")
        if not isinstance(tool_id, str) or not _BG_ID_RX.fullmatch(tool_id):
            return
        item = self._bg_key("call", tool_id)
        label = state.bg_cmds.pop(item, None)  # the call has its result: nothing more to learn from it
        call = state.bg_calls.pop(item, None)  # (ETA fix round) [the call's ts, its scope], for a command call
        if label is None:
            return  # not a command or agent call this file saw
        task = None
        if use is not None and item in state.bg_waits:
            task = use.get("taskId") if use.get("taskId") is not None else use.get("backgroundTaskId")  # (5.2 BW)
        elif use is not None and label != AGENT_LABEL:
            task = use.get("backgroundTaskId")
        elif use is not None and (use.get("status") == "async_launched" or use.get("isAsync") is True):
            task = use.get("agentId")
        if isinstance(task, str) and _BG_ID_RX.fullmatch(task):
            _bg_put(state.bg_ids, self._bg_key("task", task), item)
            run = ctx[0]
            if label == AGENT_LABEL and run.session_id is not None and schema.ID_RX.fullmatch(task):
                _bg_put_run(state, item, schema.make_run_id(run.kind, run.session_id, task))  # (fix round 3)
            if item not in state.bg:  # sent to the background without the flag: it began at its call (ETA fix round)
                at = (ctx[0], call[0], ctx[2], ctx[3]) if call is not None and call[0] <= ctx[1] else ctx
                self._bg_start(item, label, state, at, out, call[1] if call is not None else None,
                               where=call[2] if call is not None and len(call) > 2 else None)
        elif block.get("is_error") is True and item in state.bg:
            self._bg_end(item, state, ctx, out, "error")  # a background start that never ran (denied, refused, failed)

    def _bg_notices(self, texts, state: _FileState, ctx, out: list, queued: bool = False) -> None:
        """Each <task-notification> with a status other than "running" ends the item it names (by the call's
        tool_use_id, else by the task's id). Only the ids and the status are looked at, then dropped. (5.2 FN) A
        background agent's notice, the first and each later one, also gives a bg.notice (_bg_agent_notice); `queued`:
        these texts are an enqueued queue-operation's."""
        for text in texts:
            if not isinstance(text, str):
                continue
            at, seen = text.find(BG_NOTICE), 0
            while at >= 0 and seen < MAX_BLOCKS:
                seen += 1
                part = text[at:at + BG_NOTICE_SCAN]
                close = part.find("</task-notification>")
                part = part[:close] if close >= 0 else part
                status = _BG_STATUS_RX.search(part)
                if status is not None and status.group(1).lower() != "running":
                    item = None
                    by_tool = _BG_TOOL_RX.search(part)
                    if by_tool is not None:
                        found = self._bg_key("call", by_tool.group(1))
                        item = found if found in state.bg or found in state.bg_runs else None  # (FN: a later notice)
                    by_task = _BG_TASK_RX.search(part) if item is None else None
                    if by_task is not None:
                        item = state.bg_ids.get(self._bg_key("task", by_task.group(1)))
                    if item is not None and item in state.bg:  # (ETA fix round) a run killed from the UI: a stop
                        said = status.group(1).lower()
                        how = "stop" if said in BG_KILLED_STATUSES or (
                            state.bg[item] == AGENT_LABEL and said != AGENT_DONE_STATUS) else "notice"  # (5.2 BW)
                        self._bg_end(item, state, ctx, out, how)
                    if item is not None:
                        self._bg_agent_notice(item, status.group(1).lower(), part, state, ctx, out, queued)
                at = text.find(BG_NOTICE, at + len(BG_NOTICE))

    @staticmethod
    def _bg_agent_notice(item: str, said: str, part: str, state: _FileState, ctx, out: list, queued: bool) -> None:
        """5.2 FN: a completed notice of a background agent this file launched (its run is known) whose summary has a
        fixed state gives a bg.notice {item, agent_run, state}. An enqueued notice is remembered (its state's letter, in
        order) as a copy still to come; a delivered notice (a user record, an attachment) whose state is that of the
        oldest one remembered is that copy: it adds none. (review 1) One of another state is a notice of its own."""
        sub = state.bg_runs.get(item)
        found = notice_state(part) if sub is not None and said == AGENT_DONE_STATUS else None
        if found is None:
            return
        held = state.bg_queued.get(item, "")
        if not queued and held[:1] == found[0]:
            if held[1:]:
                state.bg_queued[item] = held[1:]
            else:
                del state.bg_queued[item]
            return
        if queued:
            _bg_put(state.bg_queued, item, (held + found[0])[-MAX_QUEUED:])
        run, ts, version, entry = ctx
        key = f"{item}:notice:{ts}"
        out.append(("bg.notice", run, Key(key, key), ts, {"item": item, "agent_run": sub, "state": found}, version,
                    entry))

    def _attachment_notice(self, rec: dict, src: Source, state: _FileState) -> list | None:
        """5.2 BG fix round 2: an attachment of type "queued_command" (a prompt queued while the agent was busy) that
        carries a completion notice ends the items it names, with the same id- and status-only patterns. None for any
        other attachment (still an ignored record, read for nothing)."""
        att = rec.get("attachment")
        if not isinstance(att, dict) or att.get("type") != "queued_command":
            return None
        prompt = att.get("prompt")
        texts = [prompt] if isinstance(prompt, str) else [
            b.get("text") for b in (prompt[:MAX_BLOCKS] if isinstance(prompt, list) else ())
            if isinstance(b, dict) and b.get("type") == "text"]
        return self._notice_record(rec, src, state, texts)

    def _queue_notice(self, rec: dict, src: Source, state: _FileState) -> list | None:
        """An enqueued queue-operation that carries a completion notice: its end (the time the work ended, before the
        notice is shown to the agent). None for any other queue-operation (still an ignored record, read for nothing)."""
        content = rec.get("content")
        if rec.get("operation") != "enqueue" or not isinstance(content, str):
            return None
        return self._notice_record(rec, src, state, [content], queued=True)

    def _notice_record(self, rec: dict, src: Source, state: _FileState, texts: list, queued: bool = False) -> list | None:
        """An otherwise ignored record whose `texts` hold a completion notice: the ends it gives. None when none does."""
        texts = [t for t in texts if isinstance(t, str) and BG_NOTICE in t]
        if not texts:
            return None
        self.stats.ignored_records += 1  # counted as before; only the notice's ids and status are looked at
        ts = self._ts(rec, state)
        if ts is None:
            return []
        session = self._uuid_or_none(rec.get("sessionId"))
        run = self._run(src, session, "record" if session else "path")
        out: list = []
        self._bg_notices(texts, state, (run, ts, None, None), out, queued)
        return out

    @staticmethod
    def _bg_start(item: str, label: str, state: _FileState, ctx, out: list, scope: str | None = None,
                  wait: tuple | None = None, where: str | None = None) -> None:
        run, ts, version, entry = ctx
        _bg_put(state.bg, item, label)
        data = {"item": item, "label": label}
        if wait is not None:  # (5.2 BW) a wake-up or a monitor: its kind and its own limit, a fixed enum and a number
            data["wait"], data["limit_s"] = wait
        if label == TEST_LABEL and scope != SCOPE_UNTIMED:  # (5.2 WN: a test script's run has none: never timed)
            data["scope"] = scope if scope in schema.BG_SCOPE else SCOPE_SUITE  # (ETA fix round) a fixed enum only
            if where is not None and schema.WHERE_RX.fullmatch(where):  # (5.2 SL) the trusted checkout it ran in
                data["where"] = where
        elif label == TEST_LABEL:
            data["untimed"] = True  # (5.2 SL) a test script's run, said outright: no estimate, and no child's counts
        out.append(("bg.started", run, Key(item, item), ts, data, version, entry))

    @staticmethod
    def _bg_end(item: str, state: _FileState, ctx, out: list, how: str) -> None:
        run, ts, version, entry = ctx
        label = state.bg.pop(item, None)
        data = {"item": item, "label": label} if label is not None else {"item": item}
        data["how"] = how  # (ETA fix round) notice | stop | error: a fixed enum, so a stop is no measured duration
        if state.bg_waits.pop(item, None) is not None:
            state.bg_cmds.pop(item, None)  # (5.2 BW) a late result can no longer start it again
        sub = state.bg_runs.get(item)  # (5.2 FN: kept, so the agent's later notices still name its run)
        if sub is not None:
            data["agent_run"] = sub  # (fix round 3) the background agent's own run: its items close with it
        out.append(("bg.ended", run, Key(item, item), ts, data, version, entry))

    # --- subagent meta.json ---------------------------------------------------------------------------------------------------
    def _read_meta(self, src: Source) -> dict | None:
        rel = src.rel[:-len(".jsonl")] + ".meta.json"
        uid = src.uid[:-len(".jsonl")] + ".meta.json"
        path = src.path.with_name(f"agent-{src.agent_id}.meta.json")
        try:
            before = _fileio.lstat_file(path)
            if before.st_size > MAX_META_BYTES:
                return None
            stamp = (before.st_size, before.st_mtime_ns, f"{before.st_dev}:{before.st_ino}")
            mtime_ns = before.st_mtime_ns
            titles = bool(self.titles())
            cached = self._meta_cache.get(uid)
            if cached is not None and cached[0] == stamp and cached[1] == titles:  # A7: an unchanged meta.json is
                return dict(cached[2])  # not reopened or reparsed (read again when the titles opt-in changes)
            with self._open_src(rel, path, src.root) as handle:
                doc = json.loads(handle.read(MAX_META_BYTES), parse_constant=_reject_constant)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as error:
            self.stats.read_errors += 1
            log.warning("meta error: %s", type(error).__name__)
            return None
        if not isinstance(doc, dict):
            return None
        san = self.sanitizer
        self.stats.dropped_fields += _count(doc, ALLOWED_META, IGNORED_META)
        meta = {"agent_type": san.name_or_hash(doc.get("agentType"), schema.BUILTIN_AGENT_TYPES, "agent_type"),
                "model": san.text(doc.get("model"), schema.MODEL_RX, "model"),
                "finished": san.flag(doc.get("finished")), "spawn_depth": san.integer(doc.get("spawnDepth"), 0, 64),
                "tool_use_id": san.ident(doc.get("toolUseId"), schema.ID_RX, "parent_tool_use_id"),
                "mtime_ns": mtime_ns}  # hand checks: a rewrite is a later finish (a file time, never its content)
        if titles:  # hand checks: the description, cleaned like any title, only while the opt-in is on (else never kept)
            title, hits = projects.clean_title(doc.get("description"))
            san.hits += hits
            if title is not None:
                meta["title"], meta["title_hits"] = title, hits
        self._meta_cache[uid] = (stamp, titles, dict(meta))
        return meta
