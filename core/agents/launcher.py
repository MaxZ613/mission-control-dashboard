"""Stage 4 B7: the launcher. Owned `claude -p` runs: prepare, commit (Hello-proved), start, stop, limits, re-adoption.

Run by the collector only, and the only code that starts or stops a launched process. Design and rules:
docs/briefs/s4-b7-launcher.md. In short:

  * A launch is two calls. `prepare` validates a typed request (a template id, a launch repo id, a model from the
    template's allowlist, a base, typed params), resolves the base to a commit, reads the template's bytes from a
    COMMITTED ref (`git show <ref>:pipeline-templates/<id>.json`, never the working tree), renders the prompt, and keeps
    all of it in memory under a new launch id, with a presence challenge (B1's Challenges). It answers the canonical
    summary of exactly what would run. Nothing starts. `commit` carries the presence proof over
    `launch_id \\0 nonce \\0 hex(sha256(summary))`; it is single use, re-checks the cap and the repo, and starts the run
    from the STORED data only, asynchronously (the worktree and the spawn never run on the writer thread).
  * No free text from the webview or from agent data ever reaches the prompt: only the template's committed text, with
    typed placeholders filled by validated values (a brief path under docs/briefs/ that exists at the base commit, a slot
    number, the base commit, the branch, the launch's short id).
  * The CLI: `claude -p`, the prompt on stdin, `--session-id` (a uuid4 made here; `--resume` for a resume),
    `--setting-sources project` always (the user's ~/.claude settings never apply), the template's mode (an allowlist:
    bypassPermissions, auto and --dangerously-skip-permissions are refused in this code), model, max turns and tool
    rules, `--output-format json`. Never `--no-session-persistence`: the transcript is what joins the run to the board.
  * stdout is content: it goes to a file in the private launch folder, never a pipe; at the end only the final JSON
    object's numbers and names are read (never `result`, never a `permission_denials[].tool_input`), then the file is
    deleted. stderr goes to the null device. The prompt and stdout never reach the store, a log, an alert or the UI.
  * The process tree lives in a named Job Object (core/agents/launch_jobs.py); Stop and the limits terminate the job. A
    launch that outlives the collector is re-adopted at the next start when its job reopens by name with its pid (and that
    pid's creation time) in it; the rest end as `lost`.
  * Events (schema B7 block), keyed by launch id: run.launched, launch.stop_requested, launch.ended. Content-free.

The real process, git and CLI layers are injected; `real_cli()` refuses under tests, so no test can reach a real claude.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import agents_settings, hook_settings, projects, schema, stage_checks, winsec
from . import jobs as saved_jobs  # stage 5.1 C1a (launch_jobs is the process layer; this is the job template kind)
from . import restart_helper  # stage 5.1 C2: the collector restart's shapes (argv, words, the result read)
from .launch_jobs import JobError, clean_env, job_name

PURPOSE = "mc-launch-v1"
SETTINGS_PURPOSE = "mc-settings-v1"  # B8a H2 (core/agents/presence.py SETTINGS)
LAUNCH_DIR = "launch"
STATE_FILE = "launches.json"
SETTINGS_FILE = "agents-launch.json"
SOURCE_KIND = "launcher"
ADAPTER_VERSION = "1.0.0"
AGENT_KIND = "claude-code"
TEMPLATE_DIR = "pipeline-templates"
STDOUT_SUFFIX = ".out"

# --- limits (Q7, U4): defaults and bounds -------------------------------------------------------------------------------------
MAX_RUNS_DEFAULT, MAX_RUNS_MIN, MAX_RUNS_MAX = 3, 1, 6
WALL_DEFAULT_S, WALL_MIN_S, WALL_MAX_S = 2 * 3600, 10 * 60, 8 * 3600
COST_DEFAULT, COST_MIN, COST_MAX = 30.0, 1.0, 1000.0  # $/h, the cost-rate alert's threshold (alerts only)
# stage 5.1 C5b: one loop run's time limit (Hello-approved like the other limits; the runner stops the loop at it)
LOOP_WALL_DEFAULT_S, LOOP_WALL_MIN_S, LOOP_WALL_MAX_S = 4 * 3600, 60, 12 * 3600
MAX_REPOS = 20
MAX_PENDING = 8
PREPARE_TTL_S = 120.0  # a prepared launch is good as long as B1's challenge: two minutes
MAX_RECORDS = 200  # launch records kept in the state file (the newest; ended ones go first)
MAX_SERVED = 50
MAX_TEMPLATE_BYTES = 64 * 1024
MAX_PROMPT = 32_000
MAX_STDOUT_BYTES = 8 * 1024 * 1024
MAX_SIGNATURE_BYTES = 1024
TICK_S = 1.0
GIT_TIMEOUT_S = 60.0
# C2: how long a new collector watches for the restart helper's result after it re-adopts a handed restart (the helper's
# own bounds add up to about 270 s; then the restart ends as lost). Counted from the run's start, so a collector that
# comes back late does not wait again; also how long after a hand-off a new restart is refused (fix round L-b)
RESTART_WAIT_S = 360.0

# --- the ceiling (in code, never in templates) -----------------------------------------------------------------------------
ALLOWED_MODES = ("default", "acceptEdits", "plan", "dontAsk")
REFUSED_MODES = ("bypassPermissions", "auto")  # auto: its classifier approves beyond the template
REFUSED_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--no-session-persistence")
COMMAND_TOOLS = frozenset({"Bash", "PowerShell", "BashOutput", "KillShell"})  # a template allowing one "may run commands"
END_REASONS = ("completed", "stopped", "limit", "lost", "error")
STATUSES = ("starting", "running", "stopping", "ended")
ACTIVE = frozenset({"starting", "running", "stopping"})
# Review M1: denied on every launch whatever the template allows (deny beats allow): no run may rewrite its own
# worktree settings (hooks, allow rules) or any settings*.json, even with a bare `Write` or `Edit` allow rule.
CEILING_DENY = ("Edit(.claude/**)", "Write(.claude/**)", "MultiEdit(.claude/**)", "NotebookEdit(.claude/**)",
                "Edit(**/settings*.json)", "Write(**/settings*.json)", "MultiEdit(**/settings*.json)",
                # second review M2: outside the worktree too. Claude Code's permission-rule paths are gitignore patterns;
                # `~/` is the home folder and `//` the filesystem root (an absolute path), so these cover the user's
                # ~/.claude and any .claude folder anywhere; and .git (a worktree's .git is a FILE naming its gitdir)
                "Edit(~/.claude/**)", "Write(~/.claude/**)", "MultiEdit(~/.claude/**)",
                "Edit(//**/.claude/**)", "Write(//**/.claude/**)", "MultiEdit(//**/.claude/**)",
                "Edit(.git)", "Write(.git)", "Edit(**/.git)", "Write(**/.git)",
                "Edit(**/.git/**)", "Write(**/.git/**)", "MultiEdit(**/.git/**)",
                # third review M2: the parent repo's real .git (hooks, core.fsmonitor) is outside the worktree
                "Edit(//**/.git)", "Write(//**/.git)", "MultiEdit(//**/.git)",
                "Edit(//**/.git/**)", "Write(//**/.git/**)", "MultiEdit(//**/.git/**)",
                "Edit(~/.gitconfig)", "Write(~/.gitconfig)", "Edit(~/.config/git/**)", "Write(~/.config/git/**)")
# B8a second review M1: the instruction files Claude Code (and other agents) load from a project, and so the next step
# would load through --setting-sources project; no pipeline step may write one, at any depth (deny beats allow)
INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")
PIPELINE_DENY = tuple(f"{tool}(**/{name})" for name in INSTRUCTION_FILES for tool in ("Edit", "Write", "MultiEdit"))
# third review M2: file-writing tools; an allow rule for one must name a path inside the worktree
WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
PRIVACY_LEVELS = ("off", "semi", "full")
# second review M1: a template comes from HEAD or a branch only; never a pseudo-ref, a stash, a tag or a raw object
PSEUDO_REFS = frozenset({"stash", "fetch_head", "orig_head", "merge_head", "auto_merge", "cherry_pick_head",
                         "revert_head", "bisect_head", "rebase_head", "head"})
PROMPT_PREVIEW_LINES = 5
MAX_BRIEF_CHARS = 200  # third review L1: keeps the summary's Params line printable within api.SUMMARY_RX's 300

# --- patterns -------------------------------------------------------------------------------------------------------------
TEMPLATE_ID_RX = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
TITLE_RX = re.compile(r"[A-Za-z0-9 _.,()'-]{1,60}")
MODEL_ID_RX = re.compile(r"(?:claude-[a-z0-9.-]{1,60}|haiku|sonnet|opus)")
TOOL_RULE_RX = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}(?:\((?:(?![()\"',])[\x20-\x7e]){1,200}\))?")
PLACEHOLDER_RX = re.compile(r"\{([a-z_]{1,32})\}")
REF_RX = re.compile(r"(?!-)(?!.*\.\.)(?!.*@\{)[A-Za-z0-9._/-]{1,100}")
COMMIT_RX = re.compile(r"[0-9a-f]{40}")
SHA256_RX = re.compile(r"[0-9a-f]{64}")
NONCE_RX = re.compile(r"[0-9a-f]{32}")
UUID_RX = schema.UUID_RX
SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"
BRIEF_RX = re.compile(rf"docs/briefs/(?:{SEGMENT}/){{0,4}}{SEGMENT}\.md")
REL_PATH_RX = re.compile(rf"(?:{SEGMENT}/){{0,15}}{SEGMENT}")
VERSION_RX = re.compile(r"(\d{1,4}\.\d{1,6}\.\d{1,6})")

# the typed placeholders a template's prompt and report path may use: who fills each one
PLACEHOLDERS = {"brief_path": "param", "slot": "param", "base": "auto", "branch": "auto", "launch": "auto"}
# B8a (M1): a pipeline step's typed launch params. "parent": filled by the launcher from the request's `parent_launch`
# after its validator (PARENT_VALIDATORS below: an existing, ended launch of the right template, in the same pipeline and
# repo); never sent as a param. "auto": filled by the launcher from the pipeline's records.
PLACEHOLDERS.update({"implementer_launch": "parent", "reviewer_launch": "parent", "diff_base": "auto",
                     "snapshot": "auto", "fix_round": "auto", "review_report": "auto",
                     "review_brief": "auto", "implementer_report": "auto"})  # (second review M1, L4)
# stage 5.1 C5b: the loop proposer's typed values, filled by the loop wiring from the runner's StartChild (never a param);
# only the loop-proposer template may use them
PLACEHOLDERS.update({"loop_iteration": "loop", "loop_parent": "loop", "loop_practice": "loop", "loop_check": "loop",
                     "loop_notes": "loop", "loop_tried": "loop"})  # S5 item 1: loop_tried, the already-tried list
LOOP_PROPOSER = "loop-proposer"
LOOP_PROPOSER_WRITES = frozenset({"Write(harness/**)", "Edit(harness/**)"})  # plan 5.3: its only writes
LOOP_PROPOSER_REFUSED_TOOLS = frozenset({"Agent", "Task", "WebFetch", "WebSearch", "NotebookEdit", "MultiEdit"})
TEMPLATE_KEYS = frozenset({"id", "title", "prompt", "permission_mode", "models", "allowed_tools", "disallowed_tools",
                           "max_turns", "report_path"})
PREPARE_KEYS = frozenset({"template_id", "repo", "model", "base", "params", "template_version", "template_commit",
                          "resume_from", "privacy", "parent_launch"})  # B8a M3: the app sends only parent_launch
# stage 5.1 C1a: a saved job's prepare (jobs live in pipeline-templates/jobs/, their own namespace: `job_id`, never
# `template_id`); no model, base, resume or parent
JOB_PREPARE_KEYS = frozenset({"job_id", "repo", "params", "template_version", "template_commit", "privacy"})
JOB_PREPARE_REQUIRED = frozenset({"job_id", "repo", "params"})

# --- B8a: pipelines (docs/briefs/s4-b8-templates.md "Draft 2", B8a) --------------------------------------------------------
# implementer -> second-reviewer -> fix-round -> second-reviewer ... -> stage-end-checks (B8b). The step is the template
# id; the order, the fix-round cap, the reviewer's write rules and where each step runs are rules in THIS code.
IMPLEMENTER, REVIEWER, FIX, CHECKS = "implementer", "second-reviewer", "fix-round", "stage-end-checks"
PIPELINE_STEPS = (IMPLEMENTER, REVIEWER, FIX, CHECKS)
MAX_FIX_ROUNDS = 5
VERDICT_FILE = "review-verdict.json"  # the reviewer's claim (H3): counts and enums only
REVIEW_REPORT = "review-report.md"  # the reviewer's report (its only other write)
REVIEW_PATCH = "review-diff.patch"  # base..snapshot, written by the launcher into the reviewer's worktree (H4)
REVIEW_BRIEF = "review-brief.md"  # second review M1: the brief as it was at diff_base, copied there by the launcher
MAX_BRIEF_COPY_BYTES = 512 * 1024
FIX_RESULT_RX = re.compile(r"fix-result-[0-9a-f]{8}\.json")  # a fix round's claim: fix-result-<its short id>.json
REVIEWER_WRITES = frozenset({f"Write({VERDICT_FILE})", f"Write({REVIEW_REPORT})"})
REVIEWER_MODES = ("default", "dontAsk")  # acceptEdits would accept any edit in the worktree, beyond its two files
# B8a review M2: Claude Code applies Edit rules to every built-in file-editing tool, so a bare "Edit" deny could also
# deny the two Write rules (deny beats allow). The reviewer runs in default/dontAsk mode with an allowlist, so any other
# write is refused without a prompt; the explicit denies are the tools no allowlist names a path for.
REVIEWER_DENY = ("NotebookEdit",)
MAX_CLAIM_BYTES = 2 * 1024
MAX_FINDINGS = 999
MAX_REPORT_COPY_BYTES = 512 * 1024
CLAIM_SLACK_S = 1.0  # file times tick coarser than time.time(): a file made just after the start may read up to ~16 ms early
VERDICTS = ("pass", "changes", "fail")
VERDICT_KEYS = frozenset({"verdict", "findings"})
FINDING_KEYS = ("high", "medium", "low")
FIX_KEYS = frozenset({"fixed", "skipped"})
# H4: what a snapshot never carries (the project config a run would load, and the review's own files)
SNAPSHOT_EXCLUDE = (":(exclude,icase).claude", ":(exclude,icase,glob)**/.claude/**", ":(exclude,icase).mcp.json",
                    ":(exclude,icase,glob)**/.mcp.json", f":(exclude,icase){VERDICT_FILE}", f":(exclude,icase){REVIEW_BRIEF}",
                    f":(exclude,icase){REVIEW_REPORT}", f":(exclude,icase){REVIEW_PATCH}",
                    ":(exclude,icase,glob)fix-result-*.json")
SNAPSHOT_IDENTITY = ("-c", "user.name=Mission Control", "-c", "user.email=mission-control@localhost.invalid",
                     "-c", "commit.gpgsign=false", "-c", "core.hooksPath=", "-c", "core.fsmonitor=false")
MAX_BRIEFS = 500
BRIEF_LISTING_FORMAT = "--format=%(objectmode)%x09%(path)"  # the dialog's brief listing (b9b review R5)
MAX_TEMPLATES_LISTED = 32
PREPARE_REQUIRED = frozenset({"template_id", "repo", "model", "params"})
RESULT_SUBTYPES = frozenset({"success", "error_max_turns", "error_during_execution", "error_max_budget_usd",
                             "error_max_structured_output_retries"})


class LaunchError(Exception):
    """A refused launch request. `status` is the HTTP status, `error` a fixed code, `message` fixed text (never a value)."""

    def __init__(self, status: int, error: str, message: str):
        super().__init__(message)
        self.status, self.error, self.message = status, error, message

    def answer(self) -> tuple[int, dict]:
        return self.status, {"error": self.error, "message": self.message}


class RealLaunchRefused(RuntimeError):
    """The real CLI (a real claude) was asked for under tests."""


def _under_test() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def now_ts(wall: float) -> str:
    return datetime.fromtimestamp(wall, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(wall * 1000) % 1000:03d}Z"


# --- launch settings (their own file next to agents-settings.json) ---------------------------------------------------------
@dataclass(frozen=True)
class Repo:
    id: str  # the salted hash of its path, made by the collector when it was added (events carry only this)
    path: str
    name: str


@dataclass(frozen=True)
class LaunchSettings:
    max_runs: int = MAX_RUNS_DEFAULT
    wall_s: int = WALL_DEFAULT_S
    cost_per_hour: float = COST_DEFAULT
    template_ref: str | None = None  # None: HEAD of the dashboard checkout (the branch it runs from)
    repos: tuple = ()
    status: str = "defaults"  # "defaults" | "file" | "invalid"
    approved: Approval | None = None  # B8a H1: the last Hello-approved state and its proof (None: never approved)
    requests: bool = False  # B8c: "Allow launch requests" (on only with a Hello approval that says so; a fresh install: off)
    loop_wall_s: int = LOOP_WALL_DEFAULT_S  # C5b: one loop run's time limit (Hello, like every limit)

    def repo(self, repo_id) -> Repo | None:
        return next((r for r in self.repos if r.id == repo_id), None)

    def limits(self) -> dict:
        return {"max_runs": self.max_runs, "wall_s": self.wall_s, "cost_per_hour": self.cost_per_hour}


SETTINGS_KEYS = frozenset({"version", "max_runs", "wall_s", "cost_per_hour", "template_ref", "repos", "approved",
                           "requests", "loop_wall_s"})  # B8c: a file without it is "off"


# --- B8a H1: settings carry their Hello proof -------------------------------------------------------------------------------
# A change to the template ref or the launch repos (adding, renaming OR removing one), or any change to the limits (looser
# OR tighter), is approved with Windows Hello (purpose mc-settings-v1, B1). The approved state is stored WITH its proof:
# the canonical approved doc (the limits, the template ref and the repos), its sha256, the change id, the nonce and the
# signature over `change_id \0 nonce \0 doc_sha256`. At load and at every prepare the launcher checks that proof against
# B1's last accepted key; the settings in force must lie within the approved doc (the same ref, a subset of its repos, no
# looser limit). Stage 4 A1 (the user's decision, 2026-11-22): a removal or a tightening re-signs, so the approved doc
# is always the state the app last saved, and a hand edit back up to an older, wider approval is outside it. The one
# change without Hello is turning launch requests OFF (the emergency off switch); the approved doc then still says
# "requests": true until the next Hello-approved change, and the UI says "off, but not locked" meanwhile. A missing or
# wrong proof means the ref and the repos are unapproved: prepare answers 409 "settings unapproved". A hand-edited
# agents-launch.json is never trusted. The defaults (HEAD, no repos, the default limits) need no proof.
@dataclass(frozen=True)
class Approval:
    doc: dict  # the approved state's canonical doc (approval_doc)
    doc_sha256: str
    change_id: str
    nonce: str
    signature: str  # base64, as the app sent it


APPROVAL_KEYS = frozenset({"doc", "doc_sha256", "change_id", "nonce", "signature"})
APPROVAL_DOC_KEYS = frozenset({"version", "max_runs", "wall_s", "cost_per_hour", "template_ref", "repos"})
# B8c (Draft 2 H2): a doc may also say "requests": true; one without it (every B8a-era approval) means false, no version bump


def approval_doc(settings: LaunchSettings) -> dict:
    """The part of the settings a Hello approval covers, canonical (the ref as git resolves it: None and "HEAD" agree).
    B8c: "requests" is in it only when on, so a doc with requests off is byte for byte a B8a doc."""
    doc = {"version": 1, "max_runs": settings.max_runs, "wall_s": settings.wall_s,
           "cost_per_hour": float(settings.cost_per_hour), "template_ref": template_ref_name(settings.template_ref),
           "repos": sorted([[r.id, r.path, r.name] for r in settings.repos])}
    if settings.requests:
        doc["requests"] = True
    if settings.loop_wall_s != LOOP_WALL_DEFAULT_S:  # C5b: only when changed, so older docs stay byte for byte
        doc["loop_wall_s"] = settings.loop_wall_s
    return doc


def doc_sha256(doc: Mapping) -> str:
    return hashlib.sha256(json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()


def _approval_from(value) -> Approval:
    bad = agents_settings.SettingsError("approved: malformed")
    if not isinstance(value, dict) or set(value) != APPROVAL_KEYS:
        raise bad
    doc = value["doc"]
    if not isinstance(doc, dict) or set(doc) - {"requests", "loop_wall_s"} != APPROVAL_DOC_KEYS \
            or doc.get("version") != 1 or ("requests" in doc and type(doc["requests"]) is not bool) \
            or ("loop_wall_s" in doc and not _int_in(doc["loop_wall_s"], LOOP_WALL_MIN_S, LOOP_WALL_MAX_S)) \
            or not isinstance(doc.get("repos"), list) or len(doc["repos"]) > MAX_REPOS \
            or any(not isinstance(r, list) or len(r) != 3 or not all(isinstance(x, str) for x in r) for r in doc["repos"]) \
            or not isinstance(doc.get("template_ref"), str):
        raise bad
    if not (isinstance(value["doc_sha256"], str) and SHA256_RX.fullmatch(value["doc_sha256"])
            and isinstance(value["change_id"], str) and UUID_RX.fullmatch(value["change_id"])
            and isinstance(value["nonce"], str) and NONCE_RX.fullmatch(value["nonce"])
            and isinstance(value["signature"], str) and 0 < len(value["signature"]) <= 2 * MAX_SIGNATURE_BYTES):
        raise bad
    return Approval(doc, value["doc_sha256"], value["change_id"], value["nonce"], value["signature"])


def _approval_json(approval: Approval) -> dict:
    return {"doc": approval.doc, "doc_sha256": approval.doc_sha256, "change_id": approval.change_id,
            "nonce": approval.nonce, "signature": approval.signature}


def within_approval(settings: LaunchSettings, doc: Mapping) -> bool:
    """The settings in force lie within an approved doc: the same template ref, every repo one the doc lists (same id,
    path and name), and no limit looser than the doc's. "Within", not "equal": a launch-requests OFF saves without Hello
    and keeps the doc (A1); every other change re-signs, so the doc equals what the app saved."""
    try:
        here = approval_doc(settings)
    except LaunchError:
        return False
    approved_repos = {tuple(r) for r in doc.get("repos", [])}
    return here["template_ref"] == doc.get("template_ref") \
        and all(tuple(r) in approved_repos for r in here["repos"]) \
        and _num_in(doc.get("max_runs"), 0, MAX_RUNS_MAX) and here["max_runs"] <= doc["max_runs"] \
        and _num_in(doc.get("wall_s"), 0, WALL_MAX_S) and here["wall_s"] <= doc["wall_s"] \
        and _num_in(doc.get("cost_per_hour"), 0, COST_MAX) and here["cost_per_hour"] <= doc["cost_per_hour"] \
        and (here.get("requests") is not True or doc.get("requests") is True) \
        and here.get("loop_wall_s", LOOP_WALL_DEFAULT_S) <= doc.get("loop_wall_s", LOOP_WALL_DEFAULT_S)  # C5b


def settings_message(change_id: str, nonce: str, doc_hash: str) -> bytes:
    """What an mc-settings-v1 signature covers (B1 prefixes the purpose): `change_id \\0 nonce \\0 <64 lowercase hex>`."""
    return f"{change_id}\0{nonce}\0{doc_hash}".encode("ascii")


def needs_hello(change: Mapping, old: LaunchSettings, new: LaunchSettings) -> bool:
    """H2: Hello for the template ref, adding, renaming or removing a repo, re-approving the current state, and (A1, the
    user's decision 2026-11-22) any limits change, looser or tighter, so the approved doc follows every save. Turning
    launch requests off is the one change without Hello: the emergency off switch stays instant."""
    (key, value), = change.items()
    if key in ("template_ref", "repo_add", "repo_rename", "repo_remove", "approve", "limits", "loop_wall_s"):
        return True
    if key == "requests":  # B8c: turning launch requests ON is a loosening; turning them off never needs Hello
        return value is True  # (review R2: by the switch's value, not the file's, which a hand edit may have set on)
    return False


def _int_in(value, lo, hi) -> bool:
    return type(value) is int and lo <= value <= hi


def _num_in(value, lo, hi) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and lo <= value <= hi


def validate_settings(doc) -> LaunchSettings:
    if not isinstance(doc, dict) or set(doc) - SETTINGS_KEYS or doc.get("version", 1) != 1 \
            or type(doc.get("version", 1)) is not int:
        raise agents_settings.SettingsError("not a launch settings document")
    max_runs, wall_s = doc.get("max_runs", MAX_RUNS_DEFAULT), doc.get("wall_s", WALL_DEFAULT_S)
    cost, ref, repos = doc.get("cost_per_hour", COST_DEFAULT), doc.get("template_ref"), doc.get("repos", [])
    if not _int_in(max_runs, MAX_RUNS_MIN, MAX_RUNS_MAX) or not _int_in(wall_s, WALL_MIN_S, WALL_MAX_S) \
            or not _num_in(cost, COST_MIN, COST_MAX):
        raise agents_settings.SettingsError("a limit is out of its bounds")
    if ref is not None:
        try:
            template_ref_name(ref)
        except LaunchError:
            raise agents_settings.SettingsError("the template ref is not HEAD or a branch") from None
    if not isinstance(repos, list) or len(repos) > MAX_REPOS:
        raise agents_settings.SettingsError("repos: not a bounded list")
    out = []
    for item in repos:
        if not isinstance(item, dict) or set(item) != {"id", "path", "name"} \
                or not agents_settings.valid_project_hash(item["id"]) or not isinstance(item["path"], str) \
                or not 3 <= len(item["path"]) <= 260 or agents_settings.clean_label(item["name"]) != item["name"]:
            raise agents_settings.SettingsError("repos: an entry is malformed")
        out.append(Repo(item["id"], item["path"], item["name"]))
    if len({r.id for r in out}) != len(out) or len({r.name.casefold() for r in out}) != len(out):
        raise agents_settings.SettingsError("repos: a repeat")
    approved = _approval_from(doc["approved"]) if doc.get("approved") is not None else None  # B8a H1
    requests = doc.get("requests", False)  # B8c
    if type(requests) is not bool:
        raise agents_settings.SettingsError("requests: not a switch")
    loop_wall_s = doc.get("loop_wall_s", LOOP_WALL_DEFAULT_S)  # C5b
    if not _int_in(loop_wall_s, LOOP_WALL_MIN_S, LOOP_WALL_MAX_S):
        raise agents_settings.SettingsError("loop_wall_s: out of its bounds")
    return LaunchSettings(max_runs, wall_s, float(cost), ref, tuple(out), "file", approved, requests, loop_wall_s)


def settings_doc(settings: LaunchSettings) -> dict:
    doc = {"version": 1, "max_runs": settings.max_runs, "wall_s": settings.wall_s,
           "cost_per_hour": settings.cost_per_hour, "template_ref": settings.template_ref,
           "repos": [{"id": r.id, "path": r.path, "name": r.name} for r in settings.repos]}
    if settings.approved is not None:  # B8a H1
        doc["approved"] = _approval_json(settings.approved)
    if settings.requests:  # B8c (absent: off, as a B8a file)
        doc["requests"] = True
    if settings.loop_wall_s != LOOP_WALL_DEFAULT_S:  # C5b (absent: the default)
        doc["loop_wall_s"] = settings.loop_wall_s
    return doc


def load_settings(path: Path | None, *, check=None) -> LaunchSettings:
    """The launch settings file, or the defaults (no repos: nothing can launch). Never raises; a broken or non-private
    file is `invalid` (the defaults, and the collector refuses to write over it)."""
    if path is None:
        return LaunchSettings()
    path = Path(path)
    try:
        if not os.path.lexists(path):
            return LaunchSettings()
        if not os.path.isfile(path) or os.path.islink(path) or os.path.getsize(path) > agents_settings.MAX_BYTES:
            raise agents_settings.SettingsError("not a small regular file")
        (check or winsec.check_private)(path)
        with open(path, "rb") as handle:
            doc = json.loads(handle.read(agents_settings.MAX_BYTES + 1).decode("utf-8"),
                             parse_constant=agents_settings._reject_constant)
        return validate_settings(doc)
    except (OSError, ValueError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
        return LaunchSettings(status="invalid")


def save_settings(path: Path, settings: LaunchSettings, *, harden=None, check=None) -> None:
    doc = settings_doc(validate_settings(settings_doc(settings)))
    agents_settings._write(Path(path), json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8"),
                           harden=harden, check=check)


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def apply_settings_change(settings: LaunchSettings, body, *, toplevel: Callable[[str], "str | None"],
                          repo_id: Callable[[str], str]) -> LaunchSettings:
    """One change from Settings -> Launch & approvals, exactly one of
        {"limits": {"max_runs": n, "wall_s": n, "cost_per_hour": x}}
        {"template_ref": "<ref>" | null}
        {"repo_add": {"path": "<absolute folder>", "name": "<label>"}}   the folder must be a git top level
        {"repo_rename": {"id": "h:<16 hex>", "name": "<label>"}}
        {"repo_remove": {"id": "h:<16 hex>"}}
    Raises LaunchError (400) with a fixed reason."""
    bad = LaunchError(400, "invalid request", "The change was not understood.")
    if not isinstance(body, dict) or len(body) != 1:
        raise bad
    (key, value), = body.items()
    if key == "approve":  # B8a H1: re-approve the current state with Hello (B7's settings, once)
        if value != "current":
            raise bad
        return replace(settings, status="file")
    if key == "requests":  # B8c: {"requests": true | false}
        if type(value) is not bool:
            raise bad
        return replace(settings, requests=value, status="file")
    if key == "limits":
        if not isinstance(value, dict) or set(value) != {"max_runs", "wall_s", "cost_per_hour"}:
            raise bad
        if not _int_in(value["max_runs"], MAX_RUNS_MIN, MAX_RUNS_MAX) \
                or not _int_in(value["wall_s"], WALL_MIN_S, WALL_MAX_S) \
                or not _num_in(value["cost_per_hour"], COST_MIN, COST_MAX):
            raise LaunchError(400, "out of bounds", "A limit is outside its bounds.")
        return replace(settings, max_runs=value["max_runs"], wall_s=value["wall_s"],
                       cost_per_hour=float(value["cost_per_hour"]), status="file")
    if key == "loop_wall_s":  # C5b: {"loop_wall_s": seconds} (Hello)
        if not _int_in(value, LOOP_WALL_MIN_S, LOOP_WALL_MAX_S):
            raise LaunchError(400, "out of bounds", "The loop time limit is outside its bounds.")
        return replace(settings, loop_wall_s=value, status="file")
    if key == "template_ref":
        if value is not None:
            template_ref_name(value)  # HEAD or a branch (raises 400 "invalid ref")
        return replace(settings, template_ref=value, status="file")
    if key == "repo_add":
        if not isinstance(value, dict) or set(value) != {"path", "name"} or not isinstance(value["path"], str):
            raise bad
        name = agents_settings.clean_label(value["name"])
        if name is None:
            raise LaunchError(400, "invalid label", "The name is not allowed.")
        path = value["path"]
        if len(path) > 260 or not os.path.isabs(path) or not re.match(r"[A-Za-z]:[\\/]", path) or "\0" in path:
            raise LaunchError(400, "invalid path", "The folder must be an absolute path on a drive.")
        if not os.path.isdir(path):
            raise LaunchError(400, "invalid path", "That folder does not exist.")
        top = toplevel(path)
        if top is None or _norm_path(top) != _norm_path(path):
            raise LaunchError(400, "not a repo", "That folder is not the top level of a git repository.")
        if len(settings.repos) >= MAX_REPOS:
            raise LaunchError(400, "too many repos", f"At most {MAX_REPOS} launch repos.")
        clean = os.path.normpath(path)
        if any(_norm_path(r.path) == _norm_path(clean) for r in settings.repos):
            raise LaunchError(400, "repeat", "That repository is already listed.")
        if any(r.name.casefold() == name.casefold() for r in settings.repos):
            raise LaunchError(400, "repeat", "That name is already used.")
        return replace(settings, repos=settings.repos + (Repo(repo_id(clean), clean, name),), status="file")
    if key in ("repo_rename", "repo_remove"):
        need = {"id", "name"} if key == "repo_rename" else {"id"}
        if not isinstance(value, dict) or set(value) != need or settings.repo(value.get("id")) is None:
            raise bad
        if key == "repo_remove":
            return replace(settings, repos=tuple(r for r in settings.repos if r.id != value["id"]), status="file")
        name = agents_settings.clean_label(value["name"])
        if name is None:
            raise LaunchError(400, "invalid label", "The name is not allowed.")
        if any(r.name.casefold() == name.casefold() and r.id != value["id"] for r in settings.repos):
            raise LaunchError(400, "repeat", "That name is already used.")
        return replace(settings, repos=tuple(replace(r, name=name) if r.id == value["id"] else r for r in settings.repos),
                       status="file")
    raise bad


# --- git ------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class GitResult:
    code: int
    out: bytes = b""
    refusal: str | None = None  # SG: the plain sentence when the repo's own git settings run programs (code 125)


class GitRunner:
    """git with an argument list (no shell), no window, stdin closed, a timeout. SG: the environment is safe_git's
    (an allowlist, no inherited GIT_*, no system or global config) with its overrides as GIT_CONFIG_COUNT entries (no
    fsmonitor, hooks, external diff, pager, transports, signing, auto gc...), and every call first checks the repo's own
    config: one that runs programs (filters, diff or merge drivers, config hooks, an fsmonitor command...) is refused with
    GitResult(125, refusal=<plain sentence>). Real git in tests is fine: they use temp repositories only."""

    def __init__(self, exe: str | None = None):
        self.exe = exe or shutil.which("git")

    def __call__(self, cwd: Path, args: list[str], *, timeout: float | None = None, stdin: bytes | None = None,
                 max_out: int | None = None) -> GitResult:
        timeout = GIT_TIMEOUT_S if timeout is None else timeout  # read at call time (tests lower it below their own limit)
        if self.exe is None:
            return GitResult(127)
        from core import safe_git  # (late: safe_git reads this module's SNAPSHOT_IDENTITY at its import)
        env = safe_git.agent_env()
        check = safe_git.agent_check(self.exe, cwd, env, timeout)
        if check.code != 0:
            return GitResult(check.code, refusal=check.sentence)
        # b9b S7 (planner code review): stdout goes to a temp file, not a pipe, and the wait is bounded. With a pipe,
        # subprocess.run's timeout kills git.exe only, and a grandchild (a credential helper, ssh, a hook) still holding
        # the pipe kept communicate() waiting forever, which hung the launcher's monitor thread. On a timeout the
        # whole tree is ended by git's pid (taskkill /T; never by image name).
        try:
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as given, tempfile.TemporaryFile() as err:
                if stdin is not None:  # C1a fix round M1: a request list (from a file, never a pipe: same reason as out)
                    given.write(stdin)
                    given.seek(0)
                proc = subprocess.Popen([self.exe, *args], cwd=str(cwd), stdout=out, stderr=err,
                                        stdin=subprocess.DEVNULL if stdin is None else given, env=env,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                try:
                    code = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _kill_tree(proc)
                    return GitResult(126)
                out.seek(0)
                data = out.read(MAX_TEMPLATE_BYTES * 2 if max_out is None else max_out)
                if code != 0:  # SG fix round: git's stderr is read only for the dubious-ownership sentence, then dropped
                    err.seek(0)
                    return GitResult(code, data, safe_git.agent_failure(err.read(safe_git.MAX_STDERR_BYTES)))
                return GitResult(code, data)
        except (OSError, subprocess.SubprocessError):
            return GitResult(126)


def refusal_of(done) -> str | None:
    """SG fix round: the runner's plain sentence for a refused repo (its settings run programs, or another user owns
    it), shown instead of the caller's own sentence for a git failure; None from a runner that has none."""
    refusal = getattr(done, "refusal", None)
    return refusal if isinstance(refusal, str) and refusal else None


def _kill_tree(proc) -> None:
    """b9b S7: end `proc` and everything it started, by its pid (taskkill /T on Windows), then the process itself."""
    if sys.platform == "win32":
        taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
        try:
            subprocess.run([taskkill, "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def git_toplevel(git, path: str) -> str | None:
    done = git(Path(path), ["rev-parse", "--show-toplevel"], timeout=15.0)
    if done.code != 0:
        return None
    text = done.out.decode("utf-8", "replace").strip()
    return os.path.normpath(text) if text else None


def resolve_commit(git, repo: Path, ref: str) -> str:
    if not isinstance(ref, str) or not (REF_RX.fullmatch(ref) or COMMIT_RX.fullmatch(ref)):
        raise LaunchError(400, "invalid base", "The base is not a ref or a commit.")
    done = git(repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"])
    text = done.out.decode("ascii", "replace").strip()
    if done.code != 0 or not COMMIT_RX.fullmatch(text):
        raise LaunchError(400, "unknown base", refusal_of(done) or "The base does not name a commit in that repository.")
    return text


def template_ref_name(ref) -> str:
    """Second review M1: the template ref as git should resolve it: "HEAD", or "refs/heads/<branch>" (a bare name is a
    branch). Anything else (a pseudo-ref such as FETCH_HEAD, ORIG_HEAD, MERGE_HEAD or AUTO_MERGE, the stash, a tag, a
    remote ref, a raw object id) raises LaunchError 400 "invalid ref"."""
    bad = LaunchError(400, "invalid ref", "The template ref must be HEAD or a branch.")
    if ref is None or ref == "HEAD":
        return "HEAD"
    if not isinstance(ref, str) or not REF_RX.fullmatch(ref) or ref.endswith((".lock", "/", ".")) or "//" in ref:
        raise bad
    if ref.startswith("refs/"):
        if not ref.startswith("refs/heads/"):
            raise bad
        name = ref[len("refs/heads/"):]
    else:
        name = ref
    if not name or name.startswith(("refs/", "-", "/")) or name.casefold() in PSEUDO_REFS \
            or COMMIT_RX.fullmatch(name) or re.fullmatch(r"[0-9a-f]{4,40}", name):
        raise bad
    return "refs/heads/" + name


def template_source(git, dashboard: Path, ref, commit: str | None) -> tuple[str, str]:
    """(the ref's name, the commit the template is read from). The ref resolves with `rev-parse --verify
    --end-of-options <ref>^{commit}`; a pinned `commit` (from the webview) must be a commit reachable from it
    (`merge-base --is-ancestor`), so a pin can never reach outside the configured branch."""
    name = template_ref_name(ref)
    done = git(dashboard, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}"])
    head = done.out.decode("ascii", "replace").strip()
    if done.code != 0 or not COMMIT_RX.fullmatch(head):
        raise LaunchError(404, "no template ref", refusal_of(done) or "The template ref does not name a commit.")
    if commit is None:
        return name, head
    if not isinstance(commit, str) or not COMMIT_RX.fullmatch(commit):
        raise LaunchError(400, "invalid ref", "The template commit is not a commit.")
    done = git(dashboard, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit}^{{commit}}"])
    if done.code != 0 or done.out.decode("ascii", "replace").strip() != commit:
        raise LaunchError(404, "no template ref", refusal_of(done)
                          or "The template commit is not a commit in the dashboard.")
    done = git(dashboard, ["merge-base", "--is-ancestor", "--end-of-options", commit, head])
    if done.code != 0:
        raise LaunchError(409, "not on the branch", refusal_of(done)
                          or "The template commit is not on the template ref's branch.")
    return name, commit


def project_config_in(git, repo: Path, commit: str) -> bool:
    """Second review M4: the base commit has project config a run would load (.mcp.json, or anything under .claude/)."""
    # third review M1: pathspecs are case-sensitive, but NTFS is not: a `.Claude/agents/x.md` lands where the CLI
    # reads .claude/, so list the root and compare casefolded names
    done = git(repo, ["ls-tree", "--name-only", "--end-of-options", commit])
    if done.code != 0:
        return True
    names = {line.strip().strip('"').casefold() for line in done.out.decode("utf-8", "replace").splitlines()}
    return bool(names & {".claude", ".mcp.json"})


def blob_exists(git, repo: Path, commit: str, path: str) -> bool:
    done = git(repo, ["cat-file", "-t", f"{commit}:{path}"])
    return done.code == 0 and done.out.strip() == b"blob"


def path_exists(git, repo: Path, commit: str, path: str) -> bool:
    return git(repo, ["cat-file", "-e", f"{commit}:{path}"]).code == 0


# --- templates ------------------------------------------------------------------------------------------------------------
class TemplateError(LaunchError):
    def __init__(self, message: str):
        super().__init__(400, "template refused", message)


@dataclass(frozen=True)
class Template:
    id: str
    title: str
    prompt: str
    permission_mode: str
    models: tuple
    allowed_tools: tuple
    disallowed_tools: tuple
    max_turns: int
    report_path: str | None
    version: str  # lowercase hex sha256 of the exact bytes

    @property
    def placeholders(self) -> set:
        found = set(PLACEHOLDER_RX.findall(self.prompt))
        if self.report_path:
            found |= set(PLACEHOLDER_RX.findall(self.report_path))
        return found

    @property
    def params(self) -> set:
        return {p for p in self.placeholders if PLACEHOLDERS.get(p) == "param"}

    @property
    def may_run_commands(self) -> bool:
        # review L9: an MCP tool (anything not built in) can do what its server does, commands included
        return any(rule.split("(", 1)[0] in COMMAND_TOOLS or rule.split("(", 1)[0] not in schema.BUILTIN_TOOLS
                   for rule in self.allowed_tools)


def _strict_json(raw: bytes):
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(items)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=agents_settings._reject_constant)


def _check_text(text: str, what: str) -> None:
    """Only typed placeholders may stand in braces; any other brace is refused (nothing un-typed can be filled in)."""
    stripped = PLACEHOLDER_RX.sub("", text)
    if "{" in stripped or "}" in stripped:
        raise TemplateError(f"The {what} has a brace that is not a typed placeholder.")
    for name in PLACEHOLDER_RX.findall(text):
        if name not in PLACEHOLDERS:
            raise TemplateError(f"The {what} uses a placeholder that has no type.")


def ceiling_refusal(rule: str) -> bool:
    """The launcher's own ceiling on allow rules: none may target .claude/ or a settings*.json (a run could otherwise
    widen its own permissions). Bash-capable templates are past any such rule anyway (see the scope statement)."""
    name = rule.split("(", 1)[0]
    spec = rule.split("(", 1)[1][:-1] if "(" in rule else ""
    low = spec.lower().replace("\\", "/")
    if name in WRITE_TOOLS and (not spec or low.startswith(("/", "~", "./..")) or ".." in low.split("/")
                                or ":" in low or low.lstrip("*/") == ""):
        return True  # third review M2: unscoped, absolute, home or escaping write rules reach outside the worktree
    return ".claude" in low or ".git" in low or re.search(r"settings[^/]*\.json", low) is not None


def parse_template(raw: bytes, expect_id: str) -> Template:
    if not isinstance(raw, bytes) or len(raw) > MAX_TEMPLATE_BYTES:
        raise TemplateError("The template is too large.")
    try:
        doc = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise TemplateError("The template is not valid JSON.") from None
    if not isinstance(doc, dict):
        raise TemplateError("The template is not an object.")
    if doc.get("kind") == saved_jobs.JOB_KIND:  # C1a: a job is read only from pipeline-templates/jobs/ (load_job)
        return saved_jobs.parse_job_template(doc, raw, expect_id, TemplateError, own=False)
    if "kind" in doc:  # B8b: the stage-end checks (a script: commands, no prompt, no model)
        return stage_checks.parse_script_template(doc, raw, expect_id, TemplateError)
    if set(doc) - TEMPLATE_KEYS:
        raise TemplateError("The template has a key the schema does not know.")
    missing = (TEMPLATE_KEYS - {"report_path"}) - set(doc)
    if missing:
        raise TemplateError("The template lacks a required key.")
    if not isinstance(doc["id"], str) or doc["id"] != expect_id or not TEMPLATE_ID_RX.fullmatch(doc["id"]):
        raise TemplateError("The template's id does not match its file.")
    if not isinstance(doc["title"], str) or not TITLE_RX.fullmatch(doc["title"]):
        raise TemplateError("The template's title is not plain text.")
    prompt = doc["prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT or "\0" in prompt:
        raise TemplateError("The template's prompt is empty or too long.")
    _check_text(prompt, "prompt")
    mode = doc["permission_mode"]
    if mode in REFUSED_MODES:
        raise TemplateError("The template's permission mode is refused by the launcher.")
    if mode not in ALLOWED_MODES:
        raise TemplateError("The template's permission mode is not allowed.")
    models = doc["models"]
    if not isinstance(models, list) or not 1 <= len(models) <= 8 \
            or any(not isinstance(m, str) or not MODEL_ID_RX.fullmatch(m) for m in models) \
            or len(set(models)) != len(models):
        raise TemplateError("The template's models are not a list of model ids.")
    tools = {}
    for key in ("allowed_tools", "disallowed_tools"):
        rules = doc[key]
        # C5b: the loop proposer alone may carry up to 48 deny rules (its Read/Glob/Grep triples plus B8a's four)
        cap = 48 if key == "disallowed_tools" and doc.get("id") == LOOP_PROPOSER else 32
        if not isinstance(rules, list) or len(rules) > cap \
                or any(not isinstance(r, str) or not r.isascii() or not TOOL_RULE_RX.fullmatch(r) for r in rules):
            raise TemplateError("The template's tool rules are not a list of rules.")
        tools[key] = tuple(rules)
    if any(ceiling_refusal(rule) for rule in tools["allowed_tools"]):
        raise TemplateError("An allow rule targets .claude/, .git, a settings file or a path outside the worktree: "
                            "refused by the launcher.")
    if not _int_in(doc["max_turns"], 1, 200):
        raise TemplateError("The template's max_turns is not a number from 1 to 200.")
    report = doc.get("report_path")
    if report is not None:
        if not isinstance(report, str) or not re.fullmatch(r"[A-Za-z0-9_./{}-]{1,200}", report):
            raise TemplateError("The template's report path is not a relative path.")
        _check_text(report, "report path")
        if not _clean_rel(PLACEHOLDER_RX.sub("x", report)):
            raise TemplateError("The template's report path is not a clean relative path.")
    loop_names = {n for n in PLACEHOLDER_RX.findall(prompt) if PLACEHOLDERS.get(n) == "loop"}
    if report is not None and any(PLACEHOLDERS.get(n) == "loop" for n in PLACEHOLDER_RX.findall(report)):
        raise TemplateError("A report path may not use a loop placeholder.")
    if loop_names and doc["id"] != LOOP_PROPOSER:
        raise TemplateError("Only the loop-proposer template may use the loop placeholders.")
    if doc["id"] == LOOP_PROPOSER:  # C5b (plan 5.3): reads, and writes only harness/; no commands, web, agents or MCP
        writes = {r for r in tools["allowed_tools"] if r.split("(", 1)[0] in WRITE_TOOLS}
        denied = set(tools["disallowed_tools"])
        if writes != LOOP_PROPOSER_WRITES or not set(tools["allowed_tools"]) <= set(loops.PROPOSER_ALLOW) \
                or any(r.split("(", 1)[0] in loops.READ_TOOLS for r in tools["allowed_tools"]) \
                or mode != "dontAsk" or report is not None or not loop_proposer_denies() <= denied \
                or any(r.split("(", 1)[0] in COMMAND_TOOLS or r.split("(", 1)[0] not in schema.BUILTIN_TOOLS
                       for r in tools["allowed_tools"]) \
                or not set(models) <= loops.LOOP_MODELS:
            raise TemplateError("The loop proposer may only write harness/ (no read allow: its reads come at spawn, for "
                                "its own folder only; dontAsk, its deny rules, no commands, web, agents or MCP tools).")
    if doc["id"] == REVIEWER:  # B8a H3: the reviewer reads, and writes only its verdict and its report
        writes = {r for r in tools["allowed_tools"] if r.split("(", 1)[0] in WRITE_TOOLS}
        if writes != REVIEWER_WRITES or report != REVIEW_REPORT or mode not in REVIEWER_MODES \
                or any(r.split("(", 1)[0] in COMMAND_TOOLS or r.split("(", 1)[0] not in schema.BUILTIN_TOOLS
                       for r in tools["allowed_tools"]):
            raise TemplateError("The second reviewer may only read, and write review-verdict.json and its report.")
    return Template(doc["id"], doc["title"], prompt, mode, tuple(models), tools["allowed_tools"],
                    tools["disallowed_tools"], doc["max_turns"], report, hashlib.sha256(raw).hexdigest())


def loop_proposer_denies() -> set:
    """C5b: the deny rules the loop-proposer template must carry itself (plan 5.3; the absolute ones come at run time)."""
    return {f"{t}({s})" for s in loops.PROPOSER_READ_DENY_SPECS for t in loops.READ_TOOLS} \
        | {f"{t}({s})" for s in loops.PROPOSER_WRITE_DENY_SPECS for t in loops.WRITE_DENY_TOOLS} \
        | LOOP_PROPOSER_REFUSED_TOOLS


def _clean_rel(path: str) -> bool:
    if not REL_PATH_RX.fullmatch(path):
        return False
    first = path.split("/", 1)[0].lower()
    return first not in (".git", ".claude")


def load_template(git, dashboard: Path, template_id: str, commit: str) -> Template:
    """The template's bytes at a resolved COMMIT (template_source), never the working tree."""
    if not isinstance(template_id, str) or not TEMPLATE_ID_RX.fullmatch(template_id):
        raise LaunchError(400, "invalid template", "That is not a template id.")
    if not isinstance(commit, str) or not COMMIT_RX.fullmatch(commit):
        raise LaunchError(400, "invalid ref", "The template commit is not a commit.")
    done = git(dashboard, ["show", "--no-textconv", "--end-of-options", f"{commit}:{TEMPLATE_DIR}/{template_id}.json"])
    if done.code != 0:
        raise LaunchError(404, "no template", refusal_of(done) or "No such template at the template ref.")
    return parse_template(done.out, template_id)


def load_job(git, dashboard: Path, job_id: str, commit: str) -> "saved_jobs.JobTemplate":
    """C1a: a saved job's bytes at a resolved COMMIT of the dashboard (pipeline-templates/jobs/<id>.json), never the
    working tree, parsed strictly as the dashboard's own job."""
    if not isinstance(job_id, str) or not TEMPLATE_ID_RX.fullmatch(job_id):
        raise LaunchError(400, "invalid template", "That is not a job id.")
    if not isinstance(commit, str) or not COMMIT_RX.fullmatch(commit):
        raise LaunchError(400, "invalid ref", "The template commit is not a commit.")
    done = git(dashboard, ["show", "--no-textconv", "--end-of-options", f"{commit}:{saved_jobs.JOBS_DIR}/{job_id}.json"])
    if done.code != 0:
        raise LaunchError(404, "no template", refusal_of(done) or "No such job at the template ref.")
    raw = done.out
    if len(raw) > MAX_TEMPLATE_BYTES:
        raise TemplateError("The job is too large.")
    try:
        doc = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise TemplateError("The job is not valid JSON.") from None
    job = saved_jobs.parse_job_template(doc, raw, job_id, TemplateError, own=True)
    clash = git(dashboard, ["cat-file", "-e", "--end-of-options", f"{commit}:{TEMPLATE_DIR}/{job_id}.json"])
    if clash.code == 0:  # review R8: one id, one thing (versions, "changed since last launch" and links key by it)
        raise TemplateError("A job's id is also a template's id.")
    return job


def render(text: str, values: Mapping[str, str]) -> str:
    return PLACEHOLDER_RX.sub(lambda m: values[m.group(1)], text)


def validate_params(template: Template, params, git, repo: Path, base: str, need: set | None = None) -> dict:
    """The typed params the template's placeholders need, and nothing else. A brief path is an existing file under
    docs/briefs/ in the launch repo at the base commit; a slot is 1-9. `need` (B8a M1): only these (a resume's extras)."""
    if not isinstance(params, dict) or set(params) != (template.params if need is None else need):
        raise LaunchError(400, "invalid params", "The params do not match the template's placeholders.")
    out: dict = {}
    if "brief_path" in params:
        value = params["brief_path"]
        if not isinstance(value, str) or len(value) > MAX_BRIEF_CHARS or not BRIEF_RX.fullmatch(value) \
                or "/../" in f"/{value}/":
            raise LaunchError(400, "invalid brief", "The brief must be a .md file under docs/briefs/.")
        if not brief_blob_ok(git, repo, base, value):  # b9b A2: a plain file, no case twin (as a request's brief)
            raise LaunchError(400, "invalid brief", "That brief is not in the repository at the base commit.")
        out["brief_path"] = value
    if "slot" in params:
        value = params["slot"]
        if not _int_in(value, 1, 9):
            raise LaunchError(400, "invalid slot", "The slot is a number from 1 to 9.")
        out["slot"] = value
    return out


# --- the CLI and its arguments ------------------------------------------------------------------------------------------
DESKTOP_BUNDLE_MARKERS = ("anthropicclaude", "windowsapps", "\\claude\\claude-code", "\\claude-3p\\", "\\app-")


def find_cli(env: Mapping | None = None, which=shutil.which) -> Path | None:
    """`claude` on PATH, else %USERPROFILE%\\.local\\bin\\claude.exe; never the desktop app's bundled build, and only a
    .exe (a .cmd shim would run through cmd.exe, a shell). Refused under tests: no test reaches a real claude."""
    if _under_test():
        raise RealLaunchRefused("the real claude is not available in tests")
    env = os.environ if env is None else env
    candidates = []
    found = which("claude")
    if found:
        candidates.append(Path(found))
    if env.get("USERPROFILE"):
        candidates.append(Path(env["USERPROFILE"]) / ".local" / "bin" / "claude.exe")
    for path in candidates:
        text = str(path).lower()
        if path.suffix.lower() == ".exe" and path.is_file() and not any(m in text for m in DESKTOP_BUNDLE_MARKERS):
            return path
    return None


def cli_version(path: Path) -> str | None:
    """`claude --version` (real app only: find_cli refused it under tests). The number only, or None."""
    if _under_test():
        raise RealLaunchRefused("the real claude is not available in tests")
    try:
        done = subprocess.run([str(path), "--version"], capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                              check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    match = VERSION_RX.search(done.stdout.decode("ascii", "replace")[:200])
    return match.group(1) if match else None


def _tool_name(rule: str) -> str:
    return rule.split("(", 1)[0]


def command_denies(allowed: tuple) -> list[str]:
    """Second review M3: the command tools the template does not allow by name are denied outright (deny beats allow),
    so "can't run commands" holds in the argv, not only in the summary."""
    named = {_tool_name(rule) for rule in allowed}
    return [tool for tool in sorted(COMMAND_TOOLS) if tool not in named]


def launcher_denies(allowed: tuple, reviewer: bool = False, pipeline: bool = False) -> list[str]:
    """Every deny rule the launcher adds whatever the template says (the ceiling, the command tools the template does not
    allow, a pipeline step's instruction files, and a reviewer's edit tools), in argv order."""
    return [*CEILING_DENY, *command_denies(allowed), *(PIPELINE_DENY if pipeline else ()),
            *(REVIEWER_DENY if reviewer else ())]


def argv_denies(template: "Template", *, reviewer: bool = False, pipeline: bool = False) -> list[str]:
    """The launcher's own deny rules for this template (the summary lists each one as a "Safety rule")."""
    return [r for r in launcher_denies(template.allowed_tools, reviewer, pipeline) if r not in template.disallowed_tools]


def build_argv(cli: str, *, session_id: str, resume: str | None, mode: str, model: str, max_turns: int,
               allowed: tuple = (), disallowed: tuple = (), reviewer: bool = False,
               pipeline: bool = False) -> list[str]:
    """The argument list (no shell). The prompt is NOT here: it goes on stdin. A resume continues the session `resume`
    in a NEW session whose id the launcher chose (second review M6: `--resume <old> --fork-session --session-id <new>`),
    so the run id is known before the run starts. `--strict-mcp-config` with no --mcp-config: no MCP server at all (a
    .mcp.json in the worktree adds nothing). The deny list is last (each of its rules is one argument)."""
    argv = [str(cli), "-p"]
    argv += ["--resume", resume, "--fork-session", "--session-id", session_id] if resume else ["--session-id", session_id]
    argv += ["--setting-sources", "project", "--strict-mcp-config", "--permission-mode", mode, "--model", model,
             "--max-turns", str(max_turns), "--output-format", "json"]
    if allowed:
        argv += ["--allowedTools", *allowed]
    deny = list(disallowed)
    deny += [rule for rule in launcher_denies(allowed, reviewer, pipeline) if rule not in deny]
    argv += ["--disallowedTools", *deny]
    check_argv(argv, reviewer=reviewer, pipeline=pipeline)
    return argv


def _section(argv: list[str], flag: str) -> list[str]:
    """The values after `flag`, up to the next --option (a tool rule never starts with "-")."""
    if flag not in argv:
        return []
    out = []
    for value in argv[argv.index(flag) + 1:]:
        if value.startswith("--"):
            break
        out.append(value)
    return out


def check_argv(argv: list[str], *, reviewer: bool = False, pipeline: bool = False) -> None:
    """The ceiling, checked again on the final list: a refused mode or flag, a missing --setting-sources project or
    --strict-mcp-config, an MCP config, or a missing launcher deny rule never starts. B8a H3: a reviewer's argv also
    denies every edit tool and allows no write beyond its two files, in a mode that doesn't accept edits by itself."""
    if reviewer:
        allowed = _section(argv, "--allowedTools")
        if not set(REVIEWER_DENY) <= set(_section(argv, "--disallowedTools")) \
                or {r for r in allowed if r.split("(", 1)[0] in WRITE_TOOLS} - REVIEWER_WRITES \
                or "--permission-mode" not in argv or argv[argv.index("--permission-mode") + 1] not in REVIEWER_MODES:
            raise LaunchError(500, "reviewer writes", "The reviewer's argument list allows more than its two files.")
    if any(a in REFUSED_FLAGS for a in argv):
        raise LaunchError(500, "refused flag", "A refused flag reached the argument list.")
    if "--permission-mode" not in argv or argv[argv.index("--permission-mode") + 1] not in ALLOWED_MODES:
        raise LaunchError(500, "refused mode", "A refused permission mode reached the argument list.")
    pairs = [argv[i:i + 2] for i in range(len(argv) - 1)]
    if ["--setting-sources", "project"] not in pairs or argv.count("--setting-sources") != 1:
        raise LaunchError(500, "settings sources", "--setting-sources project is missing.")
    if argv.count("--strict-mcp-config") != 1 or "--mcp-config" in argv:
        raise LaunchError(500, "mcp config", "--strict-mcp-config is missing, or an MCP config was given.")
    if "--resume" in argv and ("--fork-session" not in argv or argv.count("--session-id") != 1):
        raise LaunchError(500, "resume", "A resume must fork into the session id the launcher chose.")
    if argv.count("--disallowedTools") != 1 or argv.count("--allowedTools") > 1:
        raise LaunchError(500, "ceiling deny", "The launcher's own deny rules are missing.")
    denied = set(_section(argv, "--disallowedTools"))
    if pipeline and not set(PIPELINE_DENY) <= denied:  # (second review M1)
        raise LaunchError(500, "ceiling deny", "The launcher's own deny rules are missing.")
    if not set(CEILING_DENY) <= denied \
            or not set(command_denies(tuple(_section(argv, "--allowedTools")))) <= denied:
        raise LaunchError(500, "ceiling deny", "The launcher's own deny rules are missing.")


# --- the result (stdout's final JSON object: numbers and names only) ------------------------------------------------------
@dataclass(frozen=True)
class Result:
    num_turns: int | None = None
    total_cost_usd: float | None = None
    duration_ms: int | None = None
    is_error: bool | None = None
    subtype: str | None = None
    session_id: str | None = None
    denied: dict = field(default_factory=dict)  # tool name (built-in) or its salted hash -> count


def parse_result(raw: bytes, hash_name: Callable[[str], str]) -> Result | None:
    """The final JSON object of a `--output-format json` stdout, or None. Only these are read: num_turns,
    total_cost_usd, duration_ms, is_error, subtype (a closed list), session_id (a uuid) and the tool_name of each
    permission_denials entry (a built-in name, else its salted hash). Everything else, `result` and every `tool_input`
    included, is never looked at."""
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    doc = None
    for candidate in (text, text.rsplit("\n", 1)[-1] if "\n" in text else None):
        if not candidate:
            continue
        try:
            value = json.loads(candidate, parse_constant=agents_settings._reject_constant)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            doc = value
            break
    if doc is None or doc.get("type") != "result":
        return None

    def number(key, lo, hi, kind):
        value = doc.get(key)
        if kind is int:
            return value if _int_in(value, lo, hi) else None
        return float(value) if _num_in(value, lo, hi) else None

    denied: dict[str, int] = {}
    entries = doc.get("permission_denials")
    if isinstance(entries, list):
        for entry in entries[:10_000]:
            name = entry.get("tool_name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name or len(name) > 200:
                continue
            key = name if name in schema.BUILTIN_TOOLS else hash_name(name)
            if len(denied) < 64 or key in denied:
                denied[key] = min(denied.get(key, 0) + 1, 10 ** 6)
    subtype = doc.get("subtype")
    session = doc.get("session_id")
    return Result(number("num_turns", 0, 10 ** 6, int), number("total_cost_usd", 0, 10 ** 6, float),
                  number("duration_ms", 0, 10 ** 12, int), doc.get("is_error") if type(doc.get("is_error")) is bool
                  else None, (subtype if subtype in RESULT_SUBTYPES else schema.OTHER) if isinstance(subtype, str)
                  else None, session if isinstance(session, str) and UUID_RX.fullmatch(session) else None, denied)


def outcome_of(end_reason: str, result: Result | None) -> str:
    """The OUTCOME for a launch's end: stopped -> cancelled, limit -> interrupted, error -> fail, lost -> unknown;
    completed -> success, fail (an error result), or unknown (no readable result)."""
    if end_reason == "stopped":
        return "cancelled"
    if end_reason == "limit":
        return "interrupted"
    if end_reason == "error":
        return "fail"
    if end_reason == "lost" or result is None or result.is_error is None:
        return "unknown"
    return "fail" if result.is_error or (result.subtype not in (None, "success")) else "success"


# --- the summary (what the user sees next to Hello, and what the proof binds) ---------------------------------------------
def _ascii_line(text: str, limit: int = 200) -> str:
    """One summary line: printable ASCII only (anything else is "?"), at most `limit` characters."""
    return "".join(c if " " <= c <= "~" else "?" for c in text)[:limit]


def _about_lines(template) -> list:
    """wi-i2: a saved job's, the restart's or the stage-end script's `About: <sentence>` line, right after its title line
    (none without one). In the summary string, so Hello signs it; the parsers already refused a malformed sentence, and
    the summary's own _ascii_line and too-long checks still run over it like every line."""
    about = getattr(template, "about", None)
    return [] if about is None else [f"About: {about}"]


def summary_text(*, template: Template, changed: str, repo_name: str, base: str, branch: str, model: str,
                 params: Mapping, resume_of: str | None, limits: Mapping, hooks: bool, source: tuple = ("HEAD", ""),
                 repo_id: str = "", repo_path: str | None = None, repos_changed: str = "first launch",
                 prompt_preview: tuple = (), pipeline_lines: tuple = (), safety_rules: tuple = ()) -> str:
    """What the user approves next to Hello (and what the signature binds through its hash). `repo_path` and
    `prompt_preview` are given at privacy off only; `pipeline_lines` (B8a) at every level."""
    lines = [
        f"Template: {template.title} ({template.id}), version {template.version[:12]}",
        f"Template source: {source[0]} @ {source[1][:12]}",
        f"Changed since last launch: {changed}",
        *(["Prompt (first lines):", *(f"  > {_ascii_line(line)}" for line in prompt_preview)]
          if prompt_preview else []),
        f"Repository: {repo_name} (id {repo_id})",
        *([f"Repository path: {_ascii_line(repo_path, 260)}"] if repo_path else []),
        f"Launch repos changed since last launch: {repos_changed}",
        f"Base commit: {base}",
        f"Branch: {branch}" + (" (the earlier launch's worktree)" if resume_of else " (a new worktree)"),
        f"Model: {model}",
        f"Permission mode: {template.permission_mode}",
        *(f"Tool allowed: {rule}" for rule in template.allowed_tools),
        *([] if template.allowed_tools else ["Tools allowed: none beyond the mode"]),
        *(f"Tool denied: {rule}" for rule in template.disallowed_tools),
        "Always denied: edits under .claude/ (here, in your home folder and anywhere else), to any settings*.json "
        "and to .git (anywhere) or your git config",
        *(f"Safety rule: {rule}" for rule in safety_rules),  # B8a: each launcher deny rule, one per line
        f"Max turns: {template.max_turns}",
        "This run may run commands" if template.may_run_commands
        else "This run can't run commands (Bash, PowerShell, BashOutput and KillShell are denied)",
        "MCP servers: none (--strict-mcp-config)",
        "Params: " + (", ".join(f"{k}={v}" for k, v in sorted(params.items())) or "none"),
        f"Resumes launch: {resume_of}" if resume_of else "Resumes launch: no",
        *(_ascii_line(line, 300) for line in pipeline_lines),
        f"Limits: {limits['wall_s'] // 60} min wall clock; at most {limits['max_runs']} launched runs at once",
        "Board hooks: on" if hooks else "Board hooks: off (install the dashboard hooks for faster status)",
    ]
    return "\n".join(lines)


def _is_link(path: str) -> bool:
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda _p: False)(path)


def project_config_digest(worktree: str) -> str | None:
    """Second review M4: one sha256 over everything a run there would load as project config: every entry under
    <worktree>/.claude (names, file bytes; a link or junction is recorded as a link and never followed) and
    <worktree>/.mcp.json. None when it can't be read (a resume is then refused)."""
    root = Path(worktree)
    entries: list[tuple[str, str]] = []
    try:
        mcp = root / ".mcp.json"
        if os.path.lexists(mcp):
            entries.append((".mcp.json", "link" if _is_link(str(mcp)) else hashlib.sha256(mcp.read_bytes()).hexdigest()))
        folder = root / ".claude"
        if os.path.lexists(folder):
            if _is_link(str(folder)) or not folder.is_dir():
                entries.append((".claude", "link" if _is_link(str(folder)) else "file"))
            else:
                for here, dirs, files in os.walk(folder, followlinks=False):
                    rel = Path(here).relative_to(root).as_posix()
                    for name in sorted(dirs):
                        full = os.path.join(here, name)
                        entries.append((f"{rel}/{name}/", "link" if _is_link(full) else "dir"))
                    dirs[:] = sorted(d for d in dirs if not _is_link(os.path.join(here, d)))
                    for name in sorted(files):
                        full = os.path.join(here, name)
                        entries.append((f"{rel}/{name}", "link" if _is_link(full)
                                        else hashlib.sha256(Path(full).read_bytes()).hexdigest()))
    except OSError:
        return None
    return hashlib.sha256(json.dumps(sorted(entries)).encode("utf-8")).hexdigest()


def _config_unchanged(worktree: str, expected: str | None) -> bool:
    """The worktree's project config is still exactly what it was when the launcher started the run there."""
    if expected is None:
        return False
    found = project_config_digest(worktree)
    return found is not None and hmac.compare_digest(found, expected)


def proof_message(launch_id: str, nonce: str, summary: str) -> bytes:
    """What the presence signature covers (B1 prefixes the purpose itself). Every hash in it is lowercase hex."""
    return f"{launch_id}\0{nonce}\0{hashlib.sha256(summary.encode('utf-8')).hexdigest()}".encode("ascii")


# --- the board's hooks in the run's worktree ------------------------------------------------------------------------------
def hooks_command(mc_dir: Path | None) -> str | None:
    """The command tools/agents_hooks.py install wrote (its install record), when it is ours by shape; else None."""
    if mc_dir is None:
        return None
    try:
        record = json.loads((Path(mc_dir) / "hooks" / "installed.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    command = record.get("command") if isinstance(record, dict) else None
    return command if hook_settings.is_ours({"type": "command", "command": command}) else None


def worktree_settings_text(command: str | None) -> str:
    """<worktree>/.claude/settings.json: exactly the A5 observe entries (what install writes), or an empty object."""
    return hook_settings.merge(None, command) if command else "{}\n"


# --- B8a: the agent's claims (H3), snapshots and the reviewer's worktree (H4), resume records (H7) ----------------------------
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _claim_bytes(path: Path, after: float | None, limit: int) -> bytes | str:
    """The bytes of an agent-written file, or "missing" / "invalid". Only a regular file (no link, junction or other
    reparse point) of at most `limit` bytes, created after `after` (the file-system time taken just before the run
    started), and still the same file once opened (no swap between the check and the read). Never logged or echoed."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "invalid"
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT \
            or st.st_size > limit or after is None or st.st_nlink != 1:  # (review L4: no hard link)
        return "invalid"
    born = getattr(st, "st_birthtime", st.st_ctime)  # Windows: the creation time
    if born < after - CLAIM_SLACK_S:
        return "invalid"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return "invalid"
    try:
        opened = os.fstat(fd)
        if (opened.st_ino, opened.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(opened.st_mode):
            return "invalid"
        raw = os.read(fd, limit + 1)
    except OSError:
        return "invalid"
    finally:
        os.close(fd)
    return raw if len(raw) <= limit else "invalid"


def _count(value) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_FINDINGS else None


def parse_verdict(raw: bytes) -> tuple[str, dict | None]:
    """The reviewer's review-verdict.json, strictly: exactly {"verdict": pass|changes|fail, "findings": {"high": n,
    "medium": n, "low": n}}, ints 0-999. ("invalid", None) for anything else; the bytes are never kept or echoed."""
    try:
        doc = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return "invalid", None
    if not isinstance(doc, dict) or set(doc) != VERDICT_KEYS or doc["verdict"] not in VERDICTS \
            or not isinstance(doc["verdict"], str) or not isinstance(doc["findings"], dict) \
            or set(doc["findings"]) != set(FINDING_KEYS) or any(_count(v) is None for v in doc["findings"].values()):
        return "invalid", None
    return doc["verdict"], {k: doc["findings"][k] for k in FINDING_KEYS}


def parse_fix(raw: bytes) -> tuple[str, dict | None]:
    """A fix round's fix-result-<short>.json, strictly: exactly {"fixed": n, "skipped": n}, ints 0-999."""
    try:
        doc = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return "invalid", None
    if not isinstance(doc, dict) or set(doc) != FIX_KEYS or any(_count(v) is None for v in doc.values()):
        return "invalid", None
    return "reported", {"fixed": doc["fixed"], "skipped": doc["skipped"]}


def read_claim(path: Path, after: float | None, parse) -> tuple[str, dict | None]:
    raw = _claim_bytes(path, after, MAX_CLAIM_BYTES)
    if isinstance(raw, str):
        return raw, None
    return parse(raw)


def root_names(git, repo: Path, commit: str) -> set | None:
    """The casefolded names at a commit's root (NTFS is case-insensitive), or None when git can't list them."""
    done = git(repo, ["ls-tree", "--name-only", "-z", "--end-of-options", commit])
    if done.code != 0:
        return None
    return {name.casefold() for name in done.out.decode("utf-8", "replace").split("\0") if name}


def short_id(launch_id: str) -> str:
    return launch_id.replace("-", "")[:8]


WORKTREES_DIR = "worktrees"  # %LOCALAPPDATA%\MissionControl\worktrees (B7 hand check, the user's decision 2026-11-19)


def repo_dir_name(repo_id: str) -> str:
    """A launch repo's folder under the worktrees root: its id `h:<16 hex>` with the colon a hyphen (a valid name)."""
    return repo_id.replace(":", "-")


def worktree_for(root: Path, repo_id: str, owner_launch_id: str) -> str:
    """Where the launcher puts a launch's worktree: <root>/<repo id>/mc-<short id of the launch that made it>, with root
    %LOCALAPPDATA%\\MissionControl\\worktrees: outside every repo and every .claude folder. (B7 put them in
    <repo>/.claude/worktrees, where every write matched the launcher's own deny rule Write(//**/.claude/**).)"""
    return str(Path(root) / repo_dir_name(repo_id) / f"mc-{short_id(owner_launch_id)}")


def worktree_label(repo_id: str, owner_launch_id: str) -> str:
    """The worktree as the summary shows it (no user folder): MissionControl/worktrees/<repo id>/mc-<short id>."""
    return f"MissionControl/{WORKTREES_DIR}/{repo_dir_name(repo_id)}/mc-{short_id(owner_launch_id)}"


def old_location(worktree: str, repo_path: str) -> bool:
    """A worktree B7 made, inside its repo's .claude/worktrees (resume refuses it: launch again)."""
    return _norm_path(worktree).startswith(_norm_path(str(Path(repo_path) / ".claude" / "worktrees")) + os.sep)


def default_worktrees_root(env: Mapping | None = None) -> Path:
    env = os.environ if env is None else env
    base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "MissionControl" / WORKTREES_DIR


# --- the launcher's deny rules, matched the way Claude Code matches them (a pure check; B7 hand check) ---------------------
# Claude Code's permission rules for Read/Edit/Write paths "follow the gitignore specification" (the Claude Code
# permissions documentation, "Read & Edit"): `//path` is an absolute path from the filesystem root, `~/path` is from the
# home folder, `/path` is relative to the settings file, and `path` or `./path` relative to the current directory. As in
# gitignore, `*` matches within one path segment, `**` matches any number of segments (none included), and a pattern with
# no slash matches a name at any depth. Windows is case-insensitive, so the match is too. A drive (`C:`) is one segment.
def _segments(path: str) -> list[str]:
    return [s for s in path.replace("\\", "/").split("/") if s not in ("", ".")]


def _glob_segments(pattern: list[str], path: list[str]) -> bool:
    import fnmatch
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(_glob_segments(rest, path[i:]) for i in range(len(path) + 1))
    return bool(path) and fnmatch.fnmatchcase(path[0].casefold(), head.casefold()) and _glob_segments(rest, path[1:])


def deny_pattern_matches(spec: str, target: str, *, cwd: str, home: str) -> bool:
    """Whether a path rule's pattern (the part inside the parentheses) covers an absolute `target`, under the semantics
    above. A `/path` pattern (relative to a settings file) is matched against the cwd, as the launcher's rules come
    from the command line."""
    target_segments = _segments(target)
    if spec.startswith("//"):
        anchored = _segments(spec[2:])
    elif spec.startswith("~/"):
        anchored = _segments(home) + _segments(spec[2:])
    else:
        rel = spec[1:] if spec.startswith("/") else spec[2:] if spec.startswith("./") else spec
        parts = _segments(rel)
        if "/" not in rel.rstrip("/"):  # no slash: the name at any depth below the cwd
            parts = ["**", *parts]
        anchored = _segments(cwd) + parts
    return _glob_segments(anchored, target_segments) or (
        # gitignore: a pattern naming a folder covers everything under it
        _glob_segments(anchored + ["**"], target_segments))


def denied_write(tool: str, target: str, deny_rules, *, cwd: str, home: str) -> list[str]:
    """The deny rules that would refuse `tool` writing `target` (a bare tool name denies every use of the tool)."""
    out = []
    for rule in deny_rules:
        name, _, rest = rule.partition("(")
        if name != tool:
            continue
        if not rest:
            out.append(rule)
        elif deny_pattern_matches(rest[:-1], target, cwd=cwd, home=home):
            out.append(rule)
    return out


def worktree_listed(git, repo: Path, worktree: str, branch: str) -> bool:
    """H7: `git worktree list --porcelain` in the repo lists this worktree, on exactly this branch."""
    done = git(repo, ["worktree", "list", "--porcelain", "-z"])
    if done.code != 0:
        return False
    want = _norm_path(worktree)
    for block in done.out.decode("utf-8", "replace").split("\0\0"):
        fields = [f for f in block.split("\0") if f]
        path = next((f[len("worktree "):] for f in fields if f.startswith("worktree ")), None)
        if path is not None and _norm_path(path) == want:
            return f"branch refs/heads/{branch}" in fields
    return False


NESTED_REPO_REFUSAL = ("This worktree holds another git repository (a submodule or a nested .git), so the dashboard "
                       "won't snapshot it.")
GITLINK_MODE = b"160000"
MAX_INDEX_LISTING = 64 * 1024 * 1024


def nested_repo(git, worktree: str) -> bool | None:
    """SG fix round M1: True when the worktree's index holds a gitlink (a submodule), or an untracked folder git would
    add holds a `.git` (a nested repo: `add -A` makes it a gitlink, and a status or commit then looks inside it by
    starting git there, under that repo's own config, which the check never read). None when git can't say."""
    cwd = Path(worktree)
    index = git(cwd, ["ls-files", "--stage", "-z"], max_out=MAX_INDEX_LISTING)
    if index.code != 0 or len(index.out) >= MAX_INDEX_LISTING:
        return None
    if any(entry.startswith(GITLINK_MODE + b" ") for entry in index.out.split(b"\0")):
        return True
    untracked = git(cwd, ["-c", "core.quotepath=false", "ls-files", "--others", "--directory", "--exclude-standard",
                          "-z", "--", ".", *SNAPSHOT_EXCLUDE], max_out=MAX_INDEX_LISTING)
    if untracked.code != 0 or len(untracked.out) >= MAX_INDEX_LISTING:
        return None
    for name in untracked.out.decode("utf-8", "replace").split("\0"):
        if not name.endswith("/"):
            continue  # a file: only a folder can hold a repository
        for _folder, dirs, files in os.walk(cwd / name):
            if ".git" in dirs or ".git" in files:
                return True
            dirs[:] = [d for d in dirs if d.casefold() != ".claude"]  # never snapshotted (SNAPSHOT_EXCLUDE): side worktrees
    return False


def take_snapshot(git, worktree: str, branch: str, launch_id: str) -> str | None:
    """H4: commit the worktree on its own branch (`git -c core.hooksPath= ...`, no hooks, no fsmonitor, no signing), minus
    the project config a run would load (.claude/, .mcp.json) and the review's own files; the new commit, or None. SG
    fix round M1: None for a worktree holding a submodule or a nested repo (NESTED_REPO_REFUSAL says why)."""
    cwd = Path(worktree)
    head = git(cwd, ["symbolic-ref", "--quiet", "HEAD"])
    if head.code != 0 or head.out.decode("utf-8", "replace").strip() != f"refs/heads/{branch}":
        return None  # never commit onto another branch
    if nested_repo(git, worktree) is not False:
        return None
    if git(cwd, [*SNAPSHOT_IDENTITY, "add", "-A", "--", ".", *SNAPSHOT_EXCLUDE]).code != 0:
        return None
    if git(cwd, [*SNAPSHOT_IDENTITY, "commit", "-q", "--no-verify", "--allow-empty", "-m",
                 f"Mission Control snapshot of launch {launch_id}"]).code != 0:
        return None
    done = git(cwd, ["rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{commit}"])
    text = done.out.decode("ascii", "replace").strip()
    return text if done.code == 0 and COMMIT_RX.fullmatch(text) else None


def write_patch(git, repo: Path, base: str, snapshot: str, dest: Path) -> bool:
    """H4: base..snapshot as a patch file in the reviewer's worktree, written by git itself (the launcher never holds the
    diff): no external diff, no textconv, no colour."""
    done = git(repo, ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--binary",
                      f"--output={dest}", "--end-of-options", base, snapshot])
    return done.code == 0 and os.path.isfile(dest) and not _is_link(str(dest))


def changed_paths(git, repo: Path, base: str, snapshot: str) -> list[str] | None:
    """The paths base..snapshot adds, changes, deletes or renames (each side of a rename), or None."""
    done = git(repo, ["-c", "core.quotepath=false", "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                      "--ignore-submodules=all", "--end-of-options", base, snapshot])
    if done.code != 0:
        return None
    return [p for p in done.out.decode("utf-8", "replace").split("\0") if p]


def reviewer_inputs_touched(paths, brief_path: str | None) -> bool:
    """Second review M1: a path names an agent instruction file (any depth, any case) or the step's brief."""
    names = {n.casefold() for n in INSTRUCTION_FILES}
    brief = brief_path.casefold() if isinstance(brief_path, str) else None
    return any(p.rsplit("/", 1)[-1].casefold() in names or p.casefold() == brief for p in paths)


def write_brief(git, repo: Path, base: str, brief_path: str | None, dest: Path) -> bool:
    """Second review M1: the brief as it was at the implementer's base, into the reviewer's worktree (a new file; the
    bytes are copied, never parsed or logged)."""
    if not isinstance(brief_path, str) or not BRIEF_RX.fullmatch(brief_path):
        return False
    done = git(repo, ["cat-file", "blob", "--end-of-options", f"{base}:{brief_path}"])
    if done.code != 0 or len(done.out) > MAX_BRIEF_COPY_BYTES:
        return False
    try:
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(done.out)
    except OSError:
        return False
    return True


def copy_report(src: Path, dest: Path, after: float | None) -> bool:
    """M2: the reviewer's report into the fix round's worktree (a regular file the reviewer wrote after its start, at most
    MAX_REPORT_COPY_BYTES). Bytes are copied, never parsed, logged or stored; an existing copy is replaced."""
    raw = _claim_bytes(src, after, MAX_REPORT_COPY_BYTES)
    if isinstance(raw, str):
        return False
    try:
        if os.path.lexists(dest):
            if _is_link(str(dest)) or not os.path.isfile(dest):
                return False
            os.unlink(dest)
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
    except OSError:
        return False
    return True


# --- records ------------------------------------------------------------------------------------------------------------------
@dataclass
class Record:
    launch_id: str
    run_id: str
    session_id: str
    template_id: str
    template_version: str
    repo_id: str
    repo_path: str
    worktree: str
    branch: str
    base_commit: str
    model: str
    permission_mode: str
    may_run_commands: bool
    max_turns: int
    wall_s: int
    status: str = "starting"
    stop_by: str | None = None
    pid: int | None = None
    created: int | None = None
    started_wall: float = 0.0
    started_ts: str = ""
    ended_ts: str | None = None
    outcome: str | None = None
    end_reason: str | None = None
    report_path: str | None = None
    report_exists: bool | None = None
    resumed_from: str | None = None
    fix_round: int = 0
    pipeline_id: str | None = None
    step: str | None = None
    cli_version: str | None = None
    params: dict = field(default_factory=dict)
    num_turns: int | None = None
    total_cost_usd: float | None = None
    duration_ms: int | None = None
    is_error: bool | None = None
    subtype: str | None = None
    denied: dict = field(default_factory=dict)
    ended_run_id: str | None = None  # the run id launch.ended went on (a resume may fork a new session)
    ended_session_id: str | None = None  # the session the run ended in (a later resume continues it)
    resume_session: str | None = None  # (display fix round) the session `--resume` named (a resume or fix round)
    config_sha256: str | None = None  # second review M4: the worktree's .claude/ + .mcp.json right after the launcher
    # wrote its settings (project_config_digest); a resume needs it unchanged
    # --- B8a: pipelines -------------------------------------------------------------------------------------------------------
    parent_launch: str | None = None  # the launch this step follows (M3: the only link the app sends)
    worktree_owner: str | None = None  # the launch whose `worktree add` made this worktree (H7: mc-<its short id>)
    diff_base: str | None = None  # a reviewer: the implementer's base commit (it reviews diff_base..base_commit)
    snapshot_commit: str | None = None  # an implementer or fix round: the worktree committed at its end (H4)
    verdict: str | None = None  # a reviewer: pass | changes | fail | missing | invalid (the agent's claim, H3)
    findings: dict | None = None  # a reviewer: {high, medium, low} counts (the agent's claim)
    fix_status: str | None = None  # a fix round: reported | missing | invalid (the agent's claim, M2)
    fixed: int | None = None
    skipped: int | None = None
    started_fs: float | None = None  # the file-system time just before the start: an agent's claim file must be newer
    # --- B8b: a script launch (the stage-end checks) ------------------------------------------------------------------------
    kind: str = "agent"  # agent | script
    commands: list = field(default_factory=list)  # a script's per-command results (checks.command data, no output)
    checks_passed: bool | None = None  # every check ran and exited 0 (pytest, verify, e2e); None until it ends
    # --- C1a: a saved job (a script launch on the same path): {id, env, where, params, summary, summary_state} --------------
    job: dict | None = None
    # --- C2: the collector restart (a script-kind record with no commands): {"state": "starting" | "handed" | "done" |
    # "ended", "word": one of restart_helper.RESULT_WORDS, "seconds": int} ("handed": the helper has it; the next collector
    # matches the helper's result file to this record)
    restart: dict | None = None
    # --- C2b: started by a collector whose job allows no breakaway (the logon task's), so the run sits in the task's job
    # and keeps its instance Running; saved, so a collector that re-adopts it knows (it may run in another job, or none)
    in_task_job: bool | None = None  # (fix round L1: None = unknown, a record saved before C2b or never spawned)


RECORD_FIELDS = frozenset(Record.__dataclass_fields__)


@dataclass
class Pending:
    launch_id: str
    nonce: str
    summary: str
    created_mono: float
    record: Record
    argv: list
    prompt: bytes = field(repr=False)
    resume: bool
    hooks_text: str
    template_id: str
    template_version: str
    repos_digest: str = ""
    review: bool = False  # B8a H4: a reviewer's start (a fresh worktree at the snapshot, the patch written in it)
    report_from: str | None = None  # B8a M2: a fix round's start copies the reviewer's report from here
    report_after: float | None = None  # (the reviewer's start time on the file-system clock)
    request_id: str | None = None  # B8c: the launch request this prepare approves (consumed at commit, Draft 2 H6)
    script: "ScriptPlan | None" = None  # B8b: a script launch's resolved commands and environment
    restart: "RestartPlan | None" = None  # C2: the collector restart's fixed helper command


@dataclass
class SettingsChange:
    """B8a H2: a prepared launch-settings change waiting for its Hello proof (single use, PREPARE_TTL_S)."""
    change_id: str
    nonce: str
    summary: str
    created_mono: float
    base_sha256: str  # the full settings doc prepare saw: commit applies only if the settings still equal it
    new: LaunchSettings
    doc: dict  # approval_doc(new)
    doc_sha256: str


def repos_digest_of(settings: LaunchSettings) -> str:
    """Second review L2: the launch repos (ids and paths) as one sha256, to say when they changed since the last launch."""
    return hashlib.sha256(json.dumps(sorted((r.id, _norm_path(r.path)) for r in settings.repos)).encode()).hexdigest()


@dataclass
class Live:
    job: int | None
    process: object | None  # the spawned process (None when re-adopted after a restart)


class PresenceAdapter:
    """The one place the launcher meets the presence verifier: B1's core.agents.presence.Presence (the collector's, or the
    demo collector's in demo mode).

    The launcher never takes a message or a summary from the webview: the message is rebuilt from what prepare stored
    (launch_id, nonce, hex(sha256(summary))), and the summary the user saw is the one prepare answered. B1's parts used:
      * `issue(LAUNCH, launch_id)` -> a 32-hex nonce, or None (a full pool for this purpose: B1 keeps 32 per purpose);
      * `check()` -> a Snapshot: presence is on when there is a readable key and no off reason (B1 turns it off after
        a key-file swap, delete or garble until the user re-confirms);
      * `proof(LAUNCH, launch_id, nonce, signature, message)` -> True only when the challenge issued for this launch id
        is live (it is spent FIRST, before anything about the signature is looked at; a None signature only spends
        it) and the enrolled (last accepted) key signed `purpose \0 message` (PKCS#1 v1.5), with presence on.
    Any exception from B1 is a refusal (never a crash, never a pass)."""

    def __init__(self, inner):
        self.inner = inner

    def issue(self, purpose: str, bind: str):
        try:
            return self.inner.issue(purpose, bind)
        except Exception:  # noqa: BLE001 - a refusal is "too many pending", never a crash
            return None

    def available(self) -> bool:
        try:
            snap = self.inner.check()
            return snap.key is not None and snap.off_reason is None
        except Exception:  # noqa: BLE001 - an unreadable state is "off"
            return False

    def prove(self, purpose: str, bind: str, nonce: str, signature: bytes | None, message: bytes) -> bool:
        try:
            return self.inner.proof(purpose, bind, nonce, signature, message) is True
        except Exception:  # noqa: BLE001 - a verifier error is a refusal
            return False

    def verify(self, purpose: str, message: bytes, signature: bytes | None) -> bool:
        """B8a H1: a STORED proof checked again (no challenge: it was spent when the change was committed), by B1's last
        accepted key, with presence on."""
        if signature is None:
            return False
        try:
            return self.inner.verify(purpose, message, signature) is True
        except Exception:  # noqa: BLE001 - a verifier error is a refusal
            return False


class Launcher:
    """Owned runs. Thread-safe (one lock); never touches the store: events go out through `emit` (the collector stores
    them on its writer thread). Everything outside Python is injected:
        git        GitRunner-like: git(cwd, args, timeout=) -> GitResult
        jobs       launch_jobs.WindowsJobs-like (create, open, spawn, created, in_job, terminate, close, breakaway)
        cli        () -> (path, version) | None   (real_cli() refuses under tests)
        presence   B1's core.agents.presence.Presence, reached only through PresenceAdapter (a challenge bound to
                   the launch id; nonce + signature over the message the launcher rebuilds from its own stored
                   prepare data); None, or presence off: commit answers 503 "presence unavailable"
        start      how the start runs: a new thread by default (tests: inline)
    """

    def __init__(self, folder: Path, *, settings_path: Path, dashboard: Path, git, jobs, cli, presence, emit,
                 hash_value: Callable[[str], str], mc_dir: Path | None = None, wall=time.time, mono=time.monotonic,
                 start: Callable | None = None, harden=None, check=None, env: Mapping | None = None,
                 fs_time: Callable[[], float] = time.time, worktrees: Path | None = None,
                 toolchain: Callable[[], "stage_checks.Toolchain"] | None = None,
                 port_free: Callable[[int], bool] | None = None):
        self.folder = Path(folder)
        self.settings_path = Path(settings_path)
        self.dashboard = Path(dashboard)
        self.git, self.jobs, self.cli, self.emit = git, jobs, cli, emit
        self.presence = None if presence is None else PresenceAdapter(presence)
        self.hash_value = hash_value
        self.mc_dir = mc_dir
        self.wall, self.mono = wall, mono
        self._start_fn = start or (lambda fn: threading.Thread(target=fn, name="launch-start", daemon=True).start())
        self.harden, self.check = harden, check
        self.env = env
        self._lock = threading.RLock()
        self._pending: dict[str, Pending] = {}
        self._records: dict[str, Record] = {}
        self._live: dict[str, Live] = {}
        self._undeleted: set[str] = set()  # review M3: stdout files a lingering child still held at the end
        self._last_versions: dict[str, str] = {}
        self._last_repos: str | None = None  # second review L2: the launch repos' digest at the last commit
        self._started_mono: dict[str, float] = {}  # second review L4: the wall-clock limit runs on the monotonic clock
        self._breakaway = None
        self.counts = {"prepared": 0, "committed": 0, "refused": 0, "ended": 0, "adopted": 0, "lost": 0,
                       "emit_errors": 0, "event_errors": 0, "session_mismatch": 0,
                       "settings_unapproved": 0, "snapshot_errors": 0,  # B8a
                       # 5.2 DF-A: a state file found unreadable; saves held for it; loop runs trimmed to fit the limit
                       "state_unreadable": 0, "state_held": 0, "state_trimmed": 0}
        self.state_unreadable = False  # 5.2 DF-A: set by _load_state (see there)
        self.fs_time = fs_time  # B8a H3: the clock file times are compared with (real time: files are real)
        # where worktrees go: %LOCALAPPDATA%\MissionControl\worktrees (private, made with the ACL helper on first use)
        self.worktrees = Path(worktrees) if worktrees is not None else default_worktrees_root(env)
        self._settings_io = threading.Lock()  # B8a second review L6: settings read-check-write
        self._ending: set = set()  # B8a review M3: launches whose end is being read outside the lock
        self._settings_pending: dict[str, SettingsChange] = {}  # B8a H2
        self._settings_alert = False  # B8a H1: set when unapproved settings were found (shown until approved)
        self._owned: dict = {}  # (display fix round) (pid, created) -> (session id, resumed session) (_publish_owned)
        self._requests: dict[str, LaunchAsk] = {}  # B8c: the open launch requests (also in the state file)
        self._wiped: set[str] = set()  # b9b S3: launches whose history a wipe deleted: never re-sent at a start
        # B8b: the stage-end checks. `toolchain` resolves the absolute programs (None: prepare answers 503; the real one
        # refuses under tests); `port_free` probes a dev-server port. A running script's driver state is memory only.
        self.toolchain = toolchain
        self.port_free = port_free or stage_checks.port_free
        self._scripts: dict[str, ScriptState] = {}
        self._undeleted_dirs: set[str] = set()
        # C2: the collector restart. `restart` is restart_helper.Hooks (the collector sets it; None: the restart job is
        # refused); `_restart_wait` maps a re-adopted handed restart to the monotonic time its wait for a result ends.
        self.restart: "restart_helper.Hooks | None" = None
        self._restart_wait: dict[str, float] = {}
        # fix round M-a / L-b: the restart THIS process handed to a helper (only it refuses every commit: this collector
        # is about to go), and the monotonic time of its last hand-off (no new restart within RESTART_WAIT_S of it)
        self._handed_here: str | None = None
        self._last_handoff: float | None = None
        # C5b: the improvement loops (core/agents/loop_wiring.py); their state is saved in this launcher's state file
        self.loops = loop_wiring.LoopWiring(self)

    # --- files -------------------------------------------------------------------------------------------------------------
    def ensure_folder(self) -> None:
        if not self.folder.exists():
            self.folder.mkdir(parents=True)
            (self.harden_dir or winsec.harden_dir)(self.folder)
        (self.check or winsec.check_private)(self.folder)

    harden_dir = None  # tests may set a no-op

    def _state_path(self) -> Path:
        return self.folder / STATE_FILE

    def _stdout_path(self, launch_id: str) -> Path:
        return self.folder / f"{launch_id}{STDOUT_SUFFIX}"

    def settings(self) -> LaunchSettings:
        return load_settings(self.settings_path, check=self.check)

    def _load_state(self) -> None:
        """The state file into memory. 5.2 DF-A (security 1): one that exists but can't be read (over the size limit, not
        private, damaged, not a JSON object, or a loops part that isn't the known format) sets `state_unreadable`: loop
        launches, shadow tests and A/Bs are refused and the file is never written over (_save_state) until it is
        repaired, so its look counts can't quietly start again at 0. A missing file is a fresh start (the loops' counts
        then come from their lineage records)."""
        path = self._state_path()
        self.state_unreadable = False
        if not os.path.lexists(path):
            return
        try:
            if not path.is_file() or path.stat().st_size > self._state_limit():
                raise OSError("not a regular file within the limit")
            (self.check or winsec.check_private)(path)
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, winsec.NotPrivate, winsec.SecurityError):
            doc = None
        loops_part = doc.get("loops") if isinstance(doc, dict) else None
        if not isinstance(doc, dict) or (loops_part is not None and not (
                isinstance(loops_part, dict) and loops_part.get("format") == loop_wiring.STATE_FORMAT)):
            self.state_unreadable = True
            self.counts["state_unreadable"] += 1
            return
        for item in doc.get("records", []) if isinstance(doc.get("records"), list) else []:
            if isinstance(item, dict) and "settings_sha256" in item:  # third review L2: a 5604fac state file
                item = {k: v for k, v in item.items() if k != "settings_sha256"}  # (config_sha256 None: no resume)
            if not isinstance(item, dict) or set(item) - RECORD_FIELDS or not UUID_RX.fullmatch(str(item.get("launch_id"))):
                continue
            try:
                record = Record(**item)
            except TypeError:
                continue
            self._records[record.launch_id] = record
        for item in doc.get("requests", []) if isinstance(doc.get("requests"), list) else []:  # B8c
            ask = ask_from(item)  # review R1: nothing made in the future (it would never expire)
            if ask is not None and ask.created_wall <= self.wall() + 60 and len(self._requests) < MAX_OPEN_REQUESTS:
                self._requests[ask.request_id] = ask
            elif ask is not None and ask.created_wall <= self.wall() + 60:  # second review nit: past the cap of 3,
                self._end_request(ask, "over_cap")  # ended as history, never dropped silently
        wiped = doc.get("wiped")  # b9b S3
        if isinstance(wiped, list):
            self._wiped = {w for w in wiped if isinstance(w, str) and w in self._records}
        repos = doc.get("last_repos")
        if isinstance(repos, str) and SHA256_RX.fullmatch(repos):
            self._last_repos = repos
        versions = doc.get("last_versions")
        if isinstance(versions, dict):
            self._last_versions = {k: v for k, v in versions.items()
                                   if isinstance(k, str) and TEMPLATE_ID_RX.fullmatch(k) and isinstance(v, str)
                                   and SHA256_RX.fullmatch(v)}
        self.loops.load(doc.get("loops"))  # C5b
        self._publish_owned()  # (review R4) at once: the registry may poll before the adoption pass saves

    def _save_state(self) -> None:
        """Write the state file. 5.2 DF-A (security 1): nothing is written over a state file found unreadable at the
        load (`state_unreadable`: held until it is repaired), and never a file _load_state would refuse: past the size
        limit the oldest kept loop runs go first (loop_wiring.prune_oldest); if it still can't fit, OSError and the
        file on disk stays as it was (a loop child's write-ahead save then refuses the child)."""
        self._publish_owned()
        records = sorted(self._records.values(), key=lambda r: (r.status != "ended", r.started_wall))
        if self.state_unreadable:
            self.counts["state_held"] += 1
            return
        if len(records) > MAX_RECORDS:  # the oldest ENDED records go first; active ones are always kept
            drop = [r for r in records if r.status == "ended"][:len(records) - MAX_RECORDS]
            for r in drop:
                self._records.pop(r.launch_id, None)
        while True:
            doc = {"version": 1, "records": [asdict(r) for r in self._records.values()],
                   "last_versions": dict(sorted(self._last_versions.items())), "last_repos": self._last_repos,
                   "requests": [asdict(a) for a in self._requests.values()],  # B8c: survives a restart
                   "wiped": sorted(self._wiped & set(self._records)),  # b9b S3
                   "loops": self.loops.dump()}  # C5b
            raw = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode()
            if len(raw) <= self._state_limit():
                break
            if not self.loops.prune_oldest():
                raise OSError("the launcher state would pass its size limit")
            self.counts["state_trimmed"] += 1
        agents_settings._write(self._state_path(), raw, harden=self.harden, check=self.check)

    state_limit: int | None = None  # 5.2 DF-A: tests lower it; None: loop_wiring.STATE_MAX_BYTES (load and save alike)

    def _state_limit(self) -> int:
        return self.state_limit if self.state_limit is not None else loop_wiring.STATE_MAX_BYTES

    def carry_salt(self, new_id_of: Callable[[str], str]) -> int:
        """5.2 DF-A (security 2a): the store's salt reset calls this after the new salt is made and before anything is
        wiped (core.agents.store.Store.wipe `carry`): the loops' history and look counts go to their repos' new ids
        (loop_wiring.carry_salt). It raises when that can't be done, and the wipe is then refused."""
        return self.loops.carry_salt(new_id_of)

    # --- events -------------------------------------------------------------------------------------------------------------
    def _event(self, etype: str, run_id: str, native: str, data: dict, ts: str, kind: str = AGENT_KIND) -> dict:
        return schema.build_event(etype, agent_kind=kind, native_key=native, ts=ts, observed_ts=ts, run_id=run_id,
                                  data={k: v for k, v in data.items() if v is not None}, source_kind=SOURCE_KIND,
                                  adapter_version=ADAPTER_VERSION, auth="internal")

    def _launched_event(self, r: Record) -> dict:
        return self._event("run.launched", r.run_id, f"launch:{r.launch_id}", {
            "launch_id": r.launch_id, "template_id": r.template_id, "template_version": r.template_version,
            "pipeline_id": r.pipeline_id, "step": r.step, "params": dict(r.params), "base_commit": r.base_commit,
            "branch": self.hash_value(r.branch), "repo": r.repo_id, "cli_version": r.cli_version,
            "model": r.model if schema.MODEL_RX.fullmatch(r.model) else schema.OTHER,
            "permission_mode": r.permission_mode, "max_turns": r.max_turns,
            "limits": {"wall_s": r.wall_s, "max_runs": self.settings().max_runs},
            "resumed_from_launch": r.resumed_from, "fix_round": r.fix_round, "controllable": ["stop"],
            "session_id": r.session_id, "may_run_commands": r.may_run_commands,
            "parent_launch": r.parent_launch, "diff_base": r.diff_base,
            "project": self._repo_project(r), **_script_overrides(r)}, r.started_ts or now_ts(self.wall()),
            kind=_kind_of(r))

    def _repo_project(self, r: Record) -> str | None:
        """(display fix round) the launch repo's project: the salted hash of its folder's project key, as the transcript
        adapter would store it for a session there; None when the path names no project. The path is never stored."""
        key = projects.project_key(r.repo_path)
        return self.hash_value(key) if key is not None else None

    def _publish_owned(self) -> None:
        """(display fix round) {(pid, creation time): (session id, resumed session)} of the processes of this launcher's
        RESUMES, as ONE new dict (read without the lock by session_of_process, from the collector's registry poll). Ended
        runs stay in it (review R1): a stopped CLI can leave its registry file behind, and pid plus the exact creation
        time already names that one process, never a later one with a reused pid."""
        self._owned = {(r.pid, r.created): (r.session_id, r.resume_session) for r in self._records.values()
                       if r.pid is not None and r.created is not None and r.resume_session is not None}

    def _own_before_resume(self, record: Record, pid: int, created: int) -> None:
        """(second review L1) the spawned process, still suspended, joins the map before it can write its registry file:
        a poll between the resume and the record's save would otherwise see it under the resumed session."""
        if record.resume_session is None:
            return
        with self._lock:
            self._owned = {**self._owned, (pid, created): (record.session_id, record.resume_session)}

    def session_of_process(self, pid, created, named) -> str | None:
        """The session id the launcher gave the process `pid` created at exactly `created` (a FILETIME), when that
        process is a resume whose registry file `named` the session it resumed; else None. Second review M1: only that
        case is corrected (the CLI wrote the resumed id before forking). Any other id the file names is what the CLI
        really runs under, and is left alone, so a run whose transcript and registry agree stays one run."""
        found = self._owned.get((pid, created))
        return found[0] if found is not None and named == found[1] else None

    def _ended_event(self, r: Record) -> dict:
        return self._event("launch.ended", r.run_id, f"launch:{r.launch_id}:ended", kind=_kind_of(r), data={
            "launch_id": r.launch_id, "outcome": r.outcome, "end_reason": r.end_reason,
            "num_turns": r.num_turns, "total_cost_usd": r.total_cost_usd, "duration_ms": r.duration_ms,
            "is_error": r.is_error, "subtype": r.subtype, "denied": dict(r.denied) or None,
            "report_path": r.report_path, "report_exists": r.report_exists,
            "session_id": r.ended_session_id, "snapshot_commit": r.snapshot_commit, **_job_end_fields(r)},
            ts=r.ended_ts or now_ts(self.wall()))

    def _claim_events(self, r: Record) -> list[dict]:
        """B8a: the agent's claims at a step's end (a reviewer's verdict, a fix round's counts), as recorded."""
        ts = r.ended_ts or now_ts(self.wall())
        if r.step == REVIEWER and r.verdict is not None:
            return [self._event("review.verdict", r.run_id, f"launch:{r.launch_id}:verdict",
                                {"launch_id": r.launch_id, "verdict": r.verdict, "findings": r.findings,
                                 "claimed_by": "agent"}, ts)]
        if r.kind == "script":  # B8b
            return self._script_end_events(r, ts)
        if r.step == FIX and r.fix_status is not None:
            return [self._event("fix.reported", r.run_id, f"launch:{r.launch_id}:fix",
                                {"launch_id": r.launch_id, "status": r.fix_status, "fixed": r.fixed,
                                 "skipped": r.skipped, "claimed_by": "agent"}, ts)]
        return []

    def _emit(self, events: list[dict]) -> None:
        try:
            self.emit(events)
        except Exception:  # noqa: BLE001 - the collector's queue never refuses; a failure loses events, never a run
            self.counts["emit_errors"] += 1

    def _emit_built(self, build: Callable[[], list]) -> None:
        """Build, then emit. An event the schema refuses (never expected: every value was checked) is counted, never
        raised: a run is never left half-started or half-ended because of its event."""
        try:
            events = build()
        except schema.SchemaError:
            self.counts["event_errors"] += 1
            return
        self._emit(events)

    def forget_history(self) -> None:
        """b9b S3 (planner code review): the store was wiped (with or without a new salt). Every launch known now is
        never re-sent at a later start: start() re-emits each record's events (second review L1), which would put the
        wiped history back, under the old salt's hashes after a salt change. Launches still running keep running; their
        own end is new history and is stored.
        b9b fix round (the user's answer to open question 4, 2026-11-21): the wipe also clears the Launched list. Every
        record no active launch depends on is removed, with its stdout leftover (deleted unread). Kept: the active
        launches, every member of a pipeline that has one (next step, fix round and "at most once" read the whole
        pipeline), and their ancestors (parent, resume and worktree-owner links). A pipeline with nothing running goes
        whole: its Next step, and a request that follows it, end with "unknown parent"."""
        self.loops.forget_history()  # 5.2 FX1 (D9 chaos J): nor any loop run's (outside the lock; the save below writes it)
        with self._lock:
            keep = self._needed_records()
            for launch_id in [i for i in self._records if i not in keep]:
                del self._records[launch_id]
                try:
                    self._stdout_path(launch_id).unlink()  # a leftover is deleted UNREAD (it is content)
                except FileNotFoundError:
                    pass
                except OSError:
                    self._undeleted.add(launch_id)  # (review W7) retried on every tick until it goes (never read)
            self._wiped |= set(self._records)
            self._save_quietly()  # (review W2) the store is wiped already: the collector's wipe goes on whatever this does

    def _needed_records(self) -> set:
        """(lock held) b9b fix round: the records a wipe keeps (see forget_history)."""
        active = {i for i, r in self._records.items() if r.status in ACTIVE}  # (a launch in _live or _ending is ACTIVE)
        prepared = [p.record for p in self._pending.values()]  # review W1: a prepared launch's links count as active
        pipelines = {self._records[i].pipeline_id for i in active} | {r.pipeline_id for r in prepared}
        keep = active | {i for i, r in self._records.items() if r.pipeline_id in pipelines - {None}}
        todo = [self._records[i] for i in keep] + prepared
        while todo:  # ancestors: each id is added once, so this ends
            record = todo.pop()
            for link in (record.parent_launch, record.resumed_from, record.worktree_owner):
                if link is not None and link in self._records and link not in keep:
                    keep.add(link)
                    todo.append(self._records[link])
        return keep

    # --- start of the collector ----------------------------------------------------------------------------------------------
    def start(self) -> None:
        """At the collector's start: the state file, re-adoption, and leftover stdout files deleted unread."""
        with self._lock:
            self.ensure_folder()
            self._load_state()
            for record in list(self._records.values()):
                if record.status in ACTIVE:
                    self._adopt(record)
            # second review L1: every record's events again (a crash between the state file and the store's write loses
            # none; the store keys events by native key, INSERT OR IGNORE, so a resend changes nothing)
            for record in list(self._records.values()):
                if record.started_ts and record.launch_id not in self._wiped:  # b9b S3: a wipe's history stays wiped
                    self._emit_built(lambda r=record: [self._launched_event(r)]
                                     + ([self._ended_event(r), *self._claim_events(r)] if r.status == "ended" else []))
            self._check_restart(at_start=True)  # C2: the helper's result file (read, deleted, matched or dropped)
            if not self.settings_approved():  # B8a H1: checked at load (a hand edit while the collector was down)
                self._flag_unapproved()
            keep = {self._stdout_path(r.launch_id).name for r in self._records.values() if r.status in ACTIVE}
            for entry in self.folder.iterdir():
                if entry.name.endswith(STDOUT_SUFFIX) and entry.name not in keep:
                    try:
                        entry.unlink()  # a leftover is deleted UNREAD (it is content)
                    except OSError:
                        pass
                elif entry.name.endswith(".tmp"):
                    try:
                        entry.unlink()
                    except OSError:
                        pass
                elif entry.name.startswith((CHECKS_DIR_PREFIX, JOB_DIR_PREFIX)) and entry.is_dir():  # B8b, C1a: unread
                    saved_jobs.remove_tree(entry)  # (C1a: a read-only export too)
                    if entry.exists():  # a child of a terminated job may still hold it: retried in later ticks
                        self._undeleted_dirs.add(str(entry))
            self._save_state()
        self.loops.start()  # C5b: outside the lock (each loop's lock comes first, then this one)

    def _adopt(self, record: Record) -> None:
        if record.restart is not None:  # C2: a restart handed to the helper: wait for its result file (bounded)
            elapsed = max(0.0, self.wall() - record.started_wall)
            if record.restart.get("state") == "handed" and elapsed <= RESTART_WAIT_S:
                # fix round M-a: the wait is counted from the run's start (a collector back late does not wait again)
                self._restart_wait[record.launch_id] = self.mono() + RESTART_WAIT_S - elapsed
                record.status = "running"
            else:  # the collector went down before the helper had it: nothing restarted it on purpose
                self._finish(record, "lost", None)
            return
        if record.kind == "script":  # B8b: its driver lived in the collector: the job is ended, the run is lost
            # (b9b B3: the job is anonymous and kill-on-close, so its tree ended with the collector that held it; this
            # open finds a job only from a state written before b9b, when script jobs still had names)
            job = self.jobs.open(job_name(record.launch_id))
            if job is not None:
                self.jobs.terminate(job)
                self.jobs.close(job)
            self._finish(record, "lost", None)
            return
        job = self.jobs.open(job_name(record.launch_id))
        if job is not None and record.pid is not None and record.created is not None \
                and self.jobs.in_job(record.pid, record.created, job):
            self._live[record.launch_id] = Live(job, None)
            # second review L4: the limit runs on the monotonic clock; wall time is used once here, to carry it over
            self._started_mono[record.launch_id] = self.mono() - max(0.0, self.wall() - record.started_wall)
            self.counts["adopted"] += 1
            if record.status == "stopping":
                self.jobs.terminate(job)  # a Stop the collector could not finish before it went down
            elif record.status == "starting":
                record.status = "running"
            return
        if job is not None:
            # the job (by its unique name) holds only what this launch started, and it can't be adopted: no pid was
            # recorded (the collector went down between the spawn and recording it), the recorded process is gone
            # (review L8), or the pid now names ANOTHER process (second review L3). Whatever is in it is ended, never
            # left running unwatched; the pid itself is never acted on.
            self.jobs.terminate(job)
        self.jobs.close(job)
        # not ours to act on (the job is gone, or the pid is not the one recorded): its stdout says whether it finished
        result = self._read_result(record) if record.pid is not None else None
        self._finish(record, "completed" if result is not None else "lost", result)

    # --- prepare ------------------------------------------------------------------------------------------------------------
    def active_count(self) -> int:
        # C5b: a loop's running child holds a slot like a launch (the loop's own record holds none)
        return sum(1 for r in self._records.values() if r.status in ACTIVE) + self.loops.active_children()

    def _purge_pending(self) -> None:
        now = self.mono()
        for launch_id in [k for k, p in self._pending.items() if now - p.created_mono > PREPARE_TTL_S]:
            del self._pending[launch_id]

    def prepare(self, body, app_port: Callable[[], "int | None"] | None = None) -> tuple[int, dict]:
        """`app_port` (C1a): given only by the collector's /launch/prepare route, which only the app's signed requests
        reach: () -> the app's port found from that open connection (jobs.find_app_port), or None. Called only for a job
        with an app_port param, outside the launcher's lock (its health check calls back into the collector)."""
        try:
            if isinstance(body, dict) and "request_id" in body:  # B8c: approving a launch request
                return 200, self._prepare_request(body, app_port)
            return 200, self._prepare(body, app_port=app_port)
        except LaunchError as error:
            self.counts["refused"] += 1
            return error.answer()

    def _prepare(self, body, request: "LaunchAsk | None" = None, app_port=None) -> dict:
        if isinstance(body, dict) and "job_id" in body:  # C1a: a saved job
            return self._prepare_job(body, request, app_port)
        script = isinstance(body, dict) and body.get("template_id") == CHECKS  # B8b: a script runs no model
        required = PREPARE_REQUIRED - {"model"} if script else PREPARE_REQUIRED
        if not isinstance(body, dict) or set(body) - PREPARE_KEYS or not required <= set(body):
            raise LaunchError(400, "invalid request", "The launch request was not understood.")
        settings = self.settings()
        # B8a H1: never launch under a template ref or repo list Hello didn't approve. With Hello off the approval can't be
        # checked: the prepare goes on (as B7: no challenge, presence false) and the commit answers 503 before this check
        if self.presence is not None and self.presence.available():
            self._require_approved(settings)
        with self._lock:
            self._purge_pending()
            if len(self._pending) >= MAX_PENDING:
                raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
            if self.active_count() >= settings.max_runs:
                raise LaunchError(409, "limit reached",
                                  f"At most {settings.max_runs} launched runs at once: stop one or wait.")
        repo = settings.repo(body["repo"])
        if repo is None:
            raise LaunchError(400, "unknown repo",
                              "That launch repository is not listed in Settings -> Launch & approvals.")
        if script:
            return self._prepare_checks(body, settings, repo, request)
        found = self.cli()
        if found is None:
            raise LaunchError(503, "no cli", "Claude Code (claude.exe) was not found.")
        cli_path, version = found
        privacy = body.get("privacy", "full")
        if privacy not in PRIVACY_LEVELS:
            raise LaunchError(400, "invalid request", "privacy is off, semi or full.")
        if body["template_id"] == LOOP_PROPOSER:  # C5b: only a loop starts it (its own Hello launch), never this route
            raise LaunchError(400, "invalid template", "The loop proposer is started by an improvement loop only.")
        source = template_source(self.git, self.dashboard, settings.template_ref, body.get("template_commit"))
        template = load_template(self.git, self.dashboard, body["template_id"], source[1])
        pinned = body.get("template_version")
        if pinned is not None and (not isinstance(pinned, str) or not SHA256_RX.fullmatch(pinned)
                                   or not hmac.compare_digest(pinned, template.version)):
            raise LaunchError(409, "version mismatch", "The template at that ref is not the version asked for.")
        model = body["model"]
        if not isinstance(model, str) or model not in template.models:
            raise LaunchError(400, "invalid model", "That model is not in the template's allowlist.")
        repo_path = Path(repo.path)
        resume_of = body.get("resume_from")
        if resume_of is not None and body.get("base") is not None:
            raise LaunchError(400, "invalid request", "A resume uses the earlier launch's worktree and base.")
        link = self._link(template, body.get("parent_launch"), resume_of, repo)  # B8a M3: derived, never sent
        earlier = link.resume
        diff_base = None
        if earlier is not None:  # a resume (B7's Resume, or a fix round of the implementer line)
            base, branch, worktree = earlier.base_commit, earlier.branch, earlier.worktree
            resume_session = earlier.session_id
            owner = self._owner_of(earlier)
        elif template.id == REVIEWER:  # B8a H4: a fresh worktree at the snapshot the parent left
            if body.get("base") is not None:
                raise LaunchError(400, "invalid request", "A reviewer starts at the snapshot of the launch it follows.")
            base = resolve_commit(self.git, repo_path, link.parent.snapshot_commit)
            diff_base = link.implementer.base_commit
            names = root_names(self.git, repo_path, base)
            if names is None or names & {VERDICT_FILE, REVIEW_REPORT, REVIEW_PATCH, REVIEW_BRIEF} \
                    or project_config_in(self.git, repo_path, base):
                raise LaunchError(409, "review files in commit", "The reviewed commit already has a review file or "
                                                                 "project config, so the reviewer won't start there.")
            branch = worktree = owner = None
            resume_session = None
        else:
            base = resolve_commit(self.git, repo_path, body.get("base") or "HEAD")
            if project_config_in(self.git, repo_path, base):
                # the launcher writes .claude/settings.json itself (the board's hooks); any other project config a run
                # would load (.mcp.json, anything else under .claude/) is refused: never start under rules it didn't write
                raise LaunchError(409, "settings in base", "The base commit has .claude/ or .mcp.json; the launcher "
                                                           "writes the run's settings itself, so it won't start there.")
            branch = worktree = owner = None
            resume_session = None
        session_id = str(uuid.uuid4())  # a resume forks into this one (second review M6): the run id is known now
        # B8a M1: a resume (or a later pipeline step) keeps the params it continues, copied here and never overridable;
        # the request carries only the template's declared extras
        source_params = earlier.params if earlier is not None else (link.implementer.params if link.implementer else {})
        carried = dict(source_params)
        extras = template.params - set(carried)
        if not isinstance(body["params"], dict) or set(body["params"]) & set(carried):
            raise LaunchError(400, "invalid params", "A resume or a later step keeps its params: they can't be changed.")
        params = {**carried, **validate_params(template, body["params"], self.git, repo_path, base, need=extras)}
        if template.id == REVIEWER:  # B8a second review M1: the change under review never rewrites what judges it
            touched = changed_paths(self.git, repo_path, diff_base, base)
            if touched is None or reviewer_inputs_touched(touched, params.get("brief_path")):
                raise LaunchError(409, "instructions changed", "The change under review edits an agent instruction "
                                                               "file (CLAUDE.md, AGENTS.md) or the brief, so the "
                                                               "reviewer won't start on it.")
        launch_id = str(uuid.uuid4())
        short = short_id(launch_id)
        if earlier is None:
            branch = f"mc/{template.id}-{short}"
            worktree = worktree_for(self.worktrees, repo.id, launch_id)
            owner = launch_id
            if os.path.lexists(worktree):
                raise LaunchError(409, "worktree exists", "A worktree with that name already exists.")
        values = {"brief_path": params.get("brief_path", ""), "slot": str(params.get("slot", "")), "base": base,
                  "branch": branch, "launch": short, **self._pipeline_values(template, link, diff_base, base)}
        prompt = render(template.prompt, values)
        report = render(template.report_path, values) if template.report_path else None
        if report is not None and not _clean_rel(report):
            raise TemplateError("The report path does not render to a clean relative path.")
        last = self._last_versions.get(template.id)
        changed = "first launch" if last is None else ("no" if last == template.version
                                                       else f"yes (was {last[:12]})")
        command = hooks_command(self.mc_dir)
        repos_digest = repos_digest_of(settings)
        repos_changed = "first launch" if self._last_repos is None else (
            "no" if self._last_repos == repos_digest else "yes")
        preview = ()
        if privacy == "off" and changed != "no":  # second review M1: what changed is shown, not only that it did
            preview = tuple([line for line in prompt.splitlines() if line.strip()][:PROMPT_PREVIEW_LINES])
        resumed = earlier.launch_id if earlier is not None else None
        summary = summary_text(template=template, changed=changed, repo_name=repo.name, base=base, branch=branch,
                               model=model, params=params, resume_of=resumed, limits=settings.limits(),
                               hooks=command is not None, source=source, repo_id=repo.id,
                               repo_path=str(repo_path) if privacy == "off" else None, repos_changed=repos_changed,
                               prompt_preview=preview,
                               pipeline_lines=self._pipeline_lines(link, earlier, session_id, carried, diff_base,
                                                                   base, launch_id),
                               safety_rules=tuple(r for r in argv_denies(template, reviewer=template.id == REVIEWER,
                                                                         pipeline=template.id in PIPELINE_STEPS)))
        if request is not None:  # B8c: the request's section leads the summary (so the mc-launch-v1 digest binds it)
            summary = "\n".join([*self._request_lines(request, privacy, repo_path), summary])
        argv = build_argv(str(cli_path), session_id=session_id, resume=resume_session,
                          mode=template.permission_mode, model=model, max_turns=template.max_turns,
                          allowed=template.allowed_tools, disallowed=template.disallowed_tools,
                          reviewer=template.id == REVIEWER, pipeline=template.id in PIPELINE_STEPS)
        record = Record(launch_id=launch_id, run_id=schema.make_run_id(AGENT_KIND, session_id), session_id=session_id,
                        template_id=template.id, template_version=template.version, repo_id=repo.id,
                        repo_path=str(repo_path), worktree=worktree, branch=branch, base_commit=base, model=model,
                        permission_mode=template.permission_mode, may_run_commands=template.may_run_commands,
                        max_turns=template.max_turns, wall_s=settings.wall_s, report_path=report,
                        resumed_from=resumed, resume_session=resume_session, cli_version=version, params=params,
                        config_sha256=earlier.config_sha256 if earlier is not None else None,
                        fix_round=link.fix_round, pipeline_id=link.pipeline_id,
                        step=link.step if link.pipeline_id else None,  # (a launch outside a pipeline has no step)
                        parent_launch=link.parent.launch_id if link.parent is not None else None,
                        worktree_owner=owner, diff_base=diff_base)
        live = self.presence is not None and self.presence.available()
        nonce = self.presence.issue(PURPOSE, launch_id) if live else secrets.token_hex(16)
        if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce):  # B1's book is full (shared with launches)
            raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
        with self._lock:
            self._purge_pending()
            if len(self._pending) >= MAX_PENDING:
                raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
            fix_from = link.parent if template.id == FIX else None
            self._pending[launch_id] = Pending(launch_id, nonce, summary, self.mono(), record, argv,
                                               prompt.encode("utf-8"), earlier is not None,
                                               worktree_settings_text(command), template.id, template.version,
                                               repos_digest, review=template.id == REVIEWER,
                                               report_from=str(Path(fix_from.worktree) / REVIEW_REPORT)
                                               if fix_from is not None else None,
                                               report_after=fix_from.started_fs if fix_from is not None else None,
                                               request_id=request.request_id if request is not None else None)
            self.counts["prepared"] += 1
        return {"ok": True, "launch_id": launch_id, "nonce": nonce, "summary": summary,
                "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                "expires_in_s": PREPARE_TTL_S, "may_run_commands": template.may_run_commands,
                "presence": live}

    # --- commit -------------------------------------------------------------------------------------------------------------
    def commit(self, body, app_port: Callable[[], "int | None"] | None = None) -> tuple[int, dict]:
        try:
            return 200, self._commit(body, app_port)
        except LaunchError as error:
            self.counts["refused"] += 1
            return error.answer()

    def _commit(self, body, app_port=None) -> dict:
        if not isinstance(body, dict) or set(body) != {"launch_id", "nonce", "signature"} \
                or not isinstance(body["launch_id"], str) or not UUID_RX.fullmatch(body["launch_id"]) \
                or not isinstance(body["nonce"], str) or not NONCE_RX.fullmatch(body["nonce"]) \
                or not isinstance(body["signature"], str) or len(body["signature"]) > 2 * MAX_SIGNATURE_BYTES:
            raise LaunchError(400, "invalid request", "The commit was not understood.")
        if self.presence is None or not self.presence.available():
            raise LaunchError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        launch_id, nonce = body["launch_id"], body["nonce"]
        with self._lock:
            pending = self._pending.pop(launch_id, None)  # single use: whatever happens next, this launch is spent
        if pending is None:
            raise LaunchError(409, "unknown launch", "That launch was not prepared, or was already used.")
        try:
            return self._commit_pending(launch_id, nonce, body["signature"], pending, app_port)
        except BaseException:
            # third review L3: the launch is spent, so its challenge is too (never left live in B1's pool of 32)
            self.presence.prove(PURPOSE, launch_id, pending.nonce, None, b"")
            raise

    def _commit_pending(self, launch_id: str, nonce: str, signature_b64: str, pending, app_port=None) -> dict:
        if self.mono() - pending.created_mono > PREPARE_TTL_S:
            raise LaunchError(409, "expired", "That launch expired: prepare it again.")
        refused = LaunchError(403, "proof refused", "The Windows Hello proof was not accepted.")
        if not hmac.compare_digest(nonce, pending.nonce):
            self.presence.prove(PURPOSE, launch_id, nonce, None, b"")  # B1: any try with a known nonce uses it up
            raise refused
        try:
            signature = base64.b64decode(signature_b64, validate=True)
        except (binascii.Error, ValueError):
            signature = None  # still goes through the proof: B1 spends the challenge before it looks at the signature
        if signature is not None and not 0 < len(signature) <= MAX_SIGNATURE_BYTES:
            signature = None
        if not self.presence.prove(PURPOSE, launch_id, nonce, signature,
                                   proof_message(launch_id, nonce, pending.summary)):
            raise refused
        settings = self.settings()
        record = pending.record
        job_plan = pending.script.job if pending.script is not None else None
        if job_plan is not None and job_plan.app_ports:  # C1a fix round L4: the port Hello showed, still the app's
            try:
                port = app_port() if app_port is not None else None
            except Exception:  # noqa: BLE001
                port = None
            if any(port != shown for shown in job_plan.app_ports):
                raise LaunchError(409, "no app port", saved_jobs.PORT_CHANGED)
        if pending.restart is not None:  # C2: every refusal again, now (a run may have started since the summary)
            if self.restart is None:
                raise LaunchError(503, "restart unavailable", RESTART_UNAVAILABLE)
            again = self._restart_check(self.restart)
            if again != pending.restart:  # (C2b: every value of the plan: both tasks, pid, time, port, result, argv)
                raise LaunchError(409, "restart changed", RESTART_CHANGED)
        listed = settings.repo(record.repo_id)
        if listed is None or _norm_path(listed.path) != _norm_path(record.repo_path):
            raise LaunchError(409, "repo removed",
                              "That repository is no longer listed in Settings -> Launch & approvals.")
        self._require_approved(settings)  # B8a H1: again at commit (a settings edit between prepare and Hello)
        asked_on = self._requests_on(settings) if pending.request_id is not None else False  # B8c
        with self._lock:
            if self._restarting_here():  # C2: this collector is about to go: nothing new starts under it
                raise LaunchError(409, "restarting", RESTARTING)
            if pending.restart is not None and self._restart_blockers():  # C2: under the lock, with the record below
                raise LaunchError(409, "runs would stop", restart_blocked_text(self._restart_blockers()))
            if pending.restart is not None and self._nested_runs():  # C2b: started since the re-check, same lock
                raise LaunchError(409, "runs keep the task", restart_nested_text(self._nested_runs()))
            if pending.restart is None and self.active_count() >= settings.max_runs:  # (C2: a restart takes no slot)
                raise LaunchError(409, "limit reached",
                                  f"At most {settings.max_runs} launched runs at once: stop one or wait.")
            if any(r.status in ACTIVE and r.worktree == record.worktree for r in self._records.values()):
                raise LaunchError(409, "cannot resume", "A run is already going in that worktree.")
            if record.parent_launch is not None and self._child_blocks(record.parent_launch):  # B8a M3
                raise LaunchError(409, "step running", "A step after that launch is already going or done.")
            if any(link is not None and link != launch_id and link not in self._records
                   for link in (record.parent_launch, record.resumed_from, record.worktree_owner)):
                # b9b fix round (review W1): the launch it follows or continues was cleared since the prepare (a wipe
                # keeps a prepared launch's links, so only the MAX_RECORDS pruning can do it now): never start it blind
                raise LaunchError(409, "unknown parent", "The launch this one follows or continues is no longer known: "
                                                         "prepare it again.")
            ask = self._take_request(pending.request_id, asked_on)  # B8c: consumed with the record, under the lock
            record.status = "starting"
            record.started_wall = self.wall()
            record.started_ts = now_ts(record.started_wall)
            previous, previous_repos = self._last_versions.get(pending.template_id), self._last_repos
            self._records[launch_id] = record
            self._last_versions[pending.template_id] = pending.template_version
            self._last_repos = pending.repos_digest or previous_repos
            try:
                self._save_state()
            except Exception:  # noqa: BLE001 - review L5: roll back, so no record holds a slot it will never use
                self._records.pop(launch_id, None)
                if previous is None:
                    self._last_versions.pop(pending.template_id, None)
                else:
                    self._last_versions[pending.template_id] = previous
                self._last_repos = previous_repos
                if ask is not None:  # B8c: the request is open again (nothing was started)
                    self._requests[ask.request_id] = ask
                raise LaunchError(500, "state", "The launch state could not be saved; nothing was started.") from None
            if ask is not None:  # B8c
                self._requests[ask.request_id] = ask
                self._end_request(ask, "approved", launch_id)
            self._started_mono[launch_id] = self.mono()
            self.counts["committed"] += 1
        self._start_fn(lambda: self._run_start(pending))
        return {"ok": True, "launch_id": launch_id, "status": "starting", "run_id": record.run_id}

    # --- the start (off the writer thread, off the handler) -------------------------------------------------------------------
    def _run_start(self, pending: Pending) -> None:
        record = pending.record
        if pending.restart is not None:  # C2: the collector restart (handed to the helper, then the collector stops)
            self._restart_start(pending)
            return
        if pending.script is not None and pending.script.job is not None:  # C1a: a saved job
            self._job_start(pending)
            return
        if pending.script is not None:  # B8b
            self._script_start(pending)
            return
        try:
            if not pending.resume:
                self._ensure_worktrees(Path(record.worktree).parent)
                done = self.git(Path(record.repo_path), ["-c", "core.hooksPath=", "worktree", "add", "-b",
                                                         record.branch, record.worktree, record.base_commit])
                if done.code != 0:
                    raise LaunchError(500, "worktree", refusal_of(done) or "The worktree could not be created.")
                self._write_worktree_settings(Path(record.worktree), pending.hooks_text)
                record.config_sha256 = project_config_digest(record.worktree)  # what a resume must find unchanged
                if pending.review and not write_patch(self.git, Path(record.repo_path), record.diff_base,
                                                      record.base_commit, Path(record.worktree) / REVIEW_PATCH):
                    raise LaunchError(500, "patch", "The review's diff could not be written.")  # B8a H4
                if pending.review and not write_brief(self.git, Path(record.repo_path), record.diff_base,
                                                      record.params.get("brief_path"),
                                                      Path(record.worktree) / REVIEW_BRIEF):
                    raise LaunchError(500, "brief", "The brief could not be copied for the review.")  # (2nd rev M1)
            elif not _config_unchanged(record.worktree, record.config_sha256):
                raise LaunchError(409, "settings changed", "The worktree project config changed before the resume.")
            if pending.review and not self._job_gone(record.parent_launch):  # B8a H3: the implementer's tree is gone
                raise LaunchError(409, "parent running", "The launch it follows still has processes running.")
            if pending.report_from is not None and not copy_report(Path(pending.report_from),
                                                                   Path(record.worktree) / REVIEW_REPORT,
                                                                   pending.report_after):
                raise LaunchError(409, "no report", "The reviewer's report could not be read.")  # B8a M2
            record.started_fs = self.fs_time()  # B8a H3: an agent's claim file must be newer than this
            if any(os.path.lexists(path) for path in self._claim_paths(record)):
                raise LaunchError(409, "claim exists", "A verdict or result file is already in the worktree.")
            with self._lock:
                if record.stop_by is not None:
                    self._finish(record, "stopped", None)
                    return
            if self._breakaway is None:
                self._breakaway = self.jobs.breakaway()
            job = self.jobs.create(job_name(record.launch_id))
            stdout_path = self._stdout_path(record.launch_id)
            try:
                # exclusive create in the private launch folder (its ACL is inherited); the child gets the handle, the
                # collector closes its own copy at once (a pipe would break when the collector exits)
                with open(stdout_path, "xb") as out:
                    spawned = self.jobs.spawn(pending.argv, cwd=record.worktree, env=clean_env(self.env), stdout=out,
                                              job=job, flags=self._breakaway.flag,
                                              before_resume=lambda pid, created: self._own_before_resume(
                                                  record, pid, created))
            except BaseException:
                self.jobs.close(job)
                raise
            with self._lock:
                self._live[record.launch_id] = Live(job, spawned.process)
                record.pid, record.created, record.status = spawned.pid, spawned.created, "running"
                record.in_task_job = self._breakaway.state == "not allowed"  # C2b: it shares this collector's job
                if record.stop_by is not None:
                    record.status = "stopping"
                    self.jobs.terminate(job)
                self._save_state()
            self._emit_built(lambda: [self._launched_event(record)])
            stdin = getattr(spawned.process, "stdin", None)
            if stdin is not None:
                try:
                    stdin.write(pending.prompt)  # the prompt only on stdin, never in argv, a file or a log
                    stdin.close()
                except OSError:
                    pass
        except Exception:  # noqa: BLE001 - any failure before the run is going ends the launch as "error" (type only)
            with self._lock:
                if record.status != "ended":
                    self._emit_built(lambda: [self._launched_event(record)])
                    self._finish(record, "error", None)

    def _ensure_worktrees(self, repo_folder: Path) -> None:
        """%LOCALAPPDATA%\\MissionControl\\worktrees (private: the existing ACL helper, like the launch folder) and the
        repo's folder in it (inherits the ACL)."""
        root = self.worktrees
        if not root.exists():
            root.mkdir(parents=True)
            (self.harden_dir or winsec.harden_dir)(root)
        (self.check or winsec.check_private)(root)
        repo_folder.mkdir(exist_ok=True)

    def _write_worktree_settings(self, worktree: Path, text: str) -> None:
        folder = worktree / ".claude"
        folder.mkdir(exist_ok=True)
        fd = os.open(folder / "settings.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))

    # --- stop ---------------------------------------------------------------------------------------------------------------
    def stop(self, body) -> tuple[int, dict]:
        if not isinstance(body, dict) or set(body) != {"launch_id"} or not isinstance(body["launch_id"], str) \
                or not UUID_RX.fullmatch(body["launch_id"]):
            return 400, {"error": "invalid request", "message": "The stop was not understood."}
        with self._lock:
            record = self._records.get(body["launch_id"])
            if record is None or record.status not in ACTIVE:
                return 409, {"error": "not running", "message": "That launch is not running."}
            if record.restart is not None:  # C2: nothing of it runs in the collector to stop
                return 409, {"error": "not stoppable", "message": RESTART_NOT_STOPPABLE}
            self._request_stop(record, "user")
            return 200, {"ok": True, "launch_id": record.launch_id, "status": record.status}

    def _request_stop(self, record: Record, by: str) -> None:
        if record.stop_by is None:
            record.stop_by = by
            self._emit_built(lambda: [self._event("launch.stop_requested", record.run_id,
                                                  f"launch:{record.launch_id}:stop:{by}",
                                                  {"launch_id": record.launch_id, "by": by}, now_ts(self.wall()))])
        live = self._live.get(record.launch_id)
        if record.status == "running":
            record.status = "stopping"
        if live is not None and live.job is not None:
            self.jobs.terminate(live.job)  # the whole tree, by its job: never by image name, never a stale pid
        self._save_state()

    # --- the monitor ---------------------------------------------------------------------------------------------------------
    def tick(self) -> None:
        """Every TICK_S (the collector's launcher thread): the wall-clock limit, and the end of each run."""
        with self._lock:
            self._purge_pending()
            self._check_restart()  # C2: a re-adopted restart's result file, or the end of its wait
            self._tick_requests()  # B8c: expiry, and requests turned off in the file
            for launch_id in list(self._undeleted):
                try:
                    self._stdout_path(launch_id).unlink(missing_ok=True)
                    self._undeleted.discard(launch_id)
                except OSError:
                    pass
            for folder in list(self._undeleted_dirs):  # B8b: a script's temp folder a lingering child still held
                saved_jobs.remove_tree(folder)
                if not os.path.lexists(folder):
                    self._undeleted_dirs.discard(folder)
            now, wall = self.mono(), self.wall()
            ending = []
            for record in list(self._records.values()):
                if record.status not in ("running", "stopping") or record.launch_id in self._ending \
                        or record.kind == "script":  # (B8b: the script driver below)
                    continue
                live = self._live.get(record.launch_id)
                started = self._started_mono.get(record.launch_id)
                elapsed = now - started if started is not None else wall - record.started_wall
                if not self._exited(record, live) and elapsed >= record.wall_s:
                    self._request_stop(record, "limit")
                if self._exited(record, live):
                    reason = {"user": "stopped", "limit": "limit"}.get(record.stop_by, "completed")
                    result = self._read_result(record)
                    if live is not None and live.job is not None:
                        self.jobs.terminate(live.job)  # its tree ends before the snapshot reads the worktree
                    self._ending.add(record.launch_id)
                    ending.append((record, reason, result))
        # B8a review M3: the snapshot (git add/commit over the whole worktree) and the claim reads run outside the lock,
        # so prepare, list and commit on the channel threads never wait on them; the record ends under the lock after
        for record, reason, result in ending:
            try:
                facts = self._step_facts(record, reason)
            except Exception:  # noqa: BLE001 - a failed snapshot or read is recorded as such, never a crash of the tick
                facts = {"failed": True}
            with self._lock:
                self._ending.discard(record.launch_id)
                if record.status != "ended":
                    self._finish(record, reason, result, facts, terminated=True)
        self._tick_scripts()  # B8b
        self.loops.tick()  # C5b: outside the lock

    def _exited(self, record: Record, live: Live | None) -> bool:
        if live is not None and live.process is not None:
            return live.process.poll() is not None
        if record.pid is None or record.created is None:
            return True
        return self.jobs.created(record.pid) != record.created  # gone, or the pid now names another process

    def _read_result(self, record: Record) -> Result | None:
        path = self._stdout_path(record.launch_id)
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_STDOUT_BYTES + 1)
        except OSError:
            return None
        if len(raw) > MAX_STDOUT_BYTES:
            return None
        return parse_result(raw, self.hash_value)

    def _finish(self, record: Record, reason: str, result: Result | None, facts: dict | None = None,
                terminated: bool = False) -> None:
        live = self._live.pop(record.launch_id, None)
        self._started_mono.pop(record.launch_id, None)
        if live is not None and live.job is not None:
            if not terminated:
                self.jobs.terminate(live.job)  # whatever the run left behind in its tree ends with it
            self.jobs.close(live.job)
        try:
            self._stdout_path(record.launch_id).unlink(missing_ok=True)
        except OSError:
            self._undeleted.add(record.launch_id)  # retried on every tick until it goes (never read)
        record.status, record.end_reason = "ended", reason
        record.outcome = outcome_of(reason, result)
        record.ended_ts = now_ts(self.wall())
        if result is not None:
            record.num_turns, record.total_cost_usd, record.duration_ms = (result.num_turns, result.total_cost_usd,
                                                                           result.duration_ms)
            record.is_error, record.subtype, record.denied = result.is_error, result.subtype, dict(result.denied)
        # second review L5/M6: the session is the one the launcher gave the CLI (a resume forks into it). A result
        # naming another session is not believed (counted): the run, the cost alert and the row stay on this run.
        if result is not None and result.session_id is not None and result.session_id != record.session_id:
            self.counts["session_mismatch"] += 1
        record.ended_run_id = record.run_id
        record.ended_session_id = record.session_id
        if record.kind == "script":  # B8b: the outcome is the checks', the temp folder goes
            self._script_finish(record, reason)
        if record.report_path and record.worktree:
            record.report_exists = os.path.isfile(os.path.join(record.worktree, *record.report_path.split("/")))
        self._apply_step_facts(record, self._step_facts(record, reason) if facts is None else facts)  # B8a H3, H4, M2
        self.counts["ended"] += 1
        self.counts["lost"] += reason == "lost"
        self._emit_built(lambda: [self._ended_event(record), *self._claim_events(record)])
        try:
            self._save_state()
        except (OSError, winsec.NotPrivate, winsec.SecurityError):
            pass

    def close(self) -> None:
        """The collector stops: job handles are closed, NOT terminated (Claude runs keep going; U5). A script run can never
        be adopted (its driver is this process), so its job is terminated first (and is kill-on-close for a crash)."""
        with self._lock:
            for launch_id, live in self._live.items():
                record = self._records.get(launch_id)
                if record is not None and record.kind == "script":
                    self.jobs.terminate(live.job)
                self.jobs.close(live.job)
            self._live.clear()
        self.loops.close()  # C5b

    # --- what the dashboard reads ----------------------------------------------------------------------------------------------
    def snapshot(self) -> dict:
        settings = self.settings()
        with self._lock:
            now = self.wall()
            items = sorted(self._records.values(), key=lambda r: r.started_wall, reverse=True)[:MAX_SERVED]
            launches = [{
                "launch_id": r.launch_id, "run_id": r.ended_run_id or r.run_id, "template_id": r.template_id,
                "template_version": r.template_version, "status": r.status, "stop_by": r.stop_by,
                "started_at": r.started_ts or None, "ended_at": r.ended_ts,
                "elapsed_s": round(max(0.0, (now if r.status in ACTIVE else _ts_epoch(r.ended_ts, now))
                                       - r.started_wall), 1) if r.started_wall else 0.0,
                "wall_s": r.wall_s, "outcome": r.outcome, "end_reason": r.end_reason, "repo": r.repo_id,
                "base_commit": r.base_commit, "model": r.model, "permission_mode": r.permission_mode,
                "may_run_commands": r.may_run_commands, "resumed_from_launch": r.resumed_from, "fix_round": r.fix_round,
                "report_path": r.report_path, "report_exists": r.report_exists, "num_turns": r.num_turns,
                "total_cost_usd": r.total_cost_usd, "denied": dict(r.denied),
                # B8a: the pipeline facts, the agent's claims, and the next step (pre-filled, never launched)
                "pipeline_id": r.pipeline_id, "step": r.step, "parent_launch": r.parent_launch,
                "snapshot_commit": r.snapshot_commit, "diff_base": r.diff_base, "verdict": r.verdict,
                "findings": dict(r.findings) if r.findings else None, "fix_status": r.fix_status, "fixed": r.fixed,
                "skipped": r.skipped, "next": self._next_step(r),
                # B8b: a script launch (the stage-end checks): its kind, the checks verdict, the per-command facts
                "kind": r.kind, "checks_passed": r.checks_passed,
                "commands": [dict(c) for c in r.commands] if r.kind == "script" else None,
                # C1a: a saved job: its env, where its code came from, its typed params and its summary (numbers only)
                "job": {"id": r.job["id"], "env": r.job["env"], "where": r.job["where"],
                        "params": dict(r.job["params"]),
                        "summary": dict(r.job["summary"]) if r.job.get("summary") else None,
                        "summary_state": r.job.get("summary_state"),
                        "limit_s": r.job.get("limit_s")} if r.job else None,  # 5.3 E2b item 4
                # C2: the collector restart: its state, and the helper's word and seconds once read
                "restart": dict(r.restart) if r.restart else None} for r in items]
            running = self.active_count()
            asks = self._requests_view(now)  # B8c
        approved = self.settings_approved(settings)
        return {"ok": True, "running": running, "limits": settings.limits(),
                "presence": self.presence is not None and self.presence.available(),
                "breakaway": self._breakaway.state if self._breakaway is not None else None,
                "launches": launches, "counts": dict(self.counts),
                "settings_approved": approved, "settings_alert": self._settings_alert and not approved,
                "requests": asks, "requests_on": self._requests_on(settings, approved)}  # B8c

    def change_settings(self, body) -> tuple[int, dict]:
        with self._settings_io:  # B8a second review L6: read, check and write as one step
            return self._change_settings(body)

    def _change_settings(self, body) -> tuple[int, dict]:
        current = self.settings()
        if current.status == "invalid":
            return 503, {"error": "settings unreadable", "message": "The launch settings file could not be read."}
        try:
            new = apply_settings_change(current, body, toplevel=lambda p: git_toplevel(self.git, p),
                                        repo_id=lambda p: self.hash_value("launch-repo:" + _norm_path(p)))
        except LaunchError as error:
            return error.answer()
        if needs_hello(body, current, new):  # B8a H2: /launch/settings/prepare + commit, with a Hello proof
            if self.presence is None or not self.presence.available():  # (H2: with presence off, 503)
                return 503, {"error": "presence unavailable",
                             "message": "This change needs Windows Hello, which is not available to the dashboard yet."}
            return 403, {"error": "hello required", "message": "This change needs Windows Hello."}
        # B8c (Draft 2 H13): requests off ends the open ones, with their own reason. The end and the save are one step
        # under the lock (second review L1): a commit or an ingest (both re-read the settings under it) lands before the
        # end or sees the saved "off". Ended BEFORE the save, so a failed save still fails closed (review R3).
        with self._lock:  # (lock order: _settings_io, then _lock; nothing takes them the other way round)
            if not new.requests:
                self.end_all_requests("requests_off")
            try:
                save_settings(self.settings_path, new, harden=self.harden, check=self.check)
            except (OSError, winsec.NotPrivate, winsec.SecurityError):
                return 500, {"error": "settings not saved", "message": "The launch settings could not be saved."}
        return 200, {"ok": True, **new.limits(), "repos": len(new.repos)}


    # --- B8a: settings with Hello (H1, H2) -------------------------------------------------------------------------------------
    def settings_approved(self, settings: LaunchSettings | None = None) -> bool:
        """H1: the settings in force lie within a Hello-approved doc whose stored proof verifies by B1's last accepted key
        (or within the defaults, which need none). Never raises."""
        settings = self.settings() if settings is None else settings
        if settings.status == "invalid":
            return False
        approval = settings.approved
        if approval is None:
            return within_approval(settings, approval_doc(LaunchSettings()))
        if not hmac.compare_digest(doc_sha256(approval.doc), approval.doc_sha256) \
                or not within_approval(settings, approval.doc) or self.presence is None:
            return False
        try:
            signature = base64.b64decode(approval.signature, validate=True)
        except (binascii.Error, ValueError):
            return False
        return self.presence.verify(SETTINGS_PURPOSE, settings_message(approval.change_id, approval.nonce,
                                                                       approval.doc_sha256), signature)

    def _flag_unapproved(self) -> None:
        self.counts["settings_unapproved"] += 1
        if not self._settings_alert:
            log_warning("launch settings unapproved")  # a fixed text: never a value
        self._settings_alert = True

    def _require_approved(self, settings: LaunchSettings) -> None:
        if not self.settings_approved(settings):
            self._flag_unapproved()
            raise LaunchError(409, "settings unapproved", "The launch settings (template ref, launch repos) are not "
                                                          "approved with Windows Hello: approve them in Settings -> "
                                                          "Launch & approvals.")

    def prepare_settings(self, body) -> tuple[int, dict]:
        try:
            return 200, self._prepare_settings(body)
        except LaunchError as error:
            return error.answer()

    def _prepare_settings(self, body) -> dict:
        if not isinstance(body, dict) or set(body) - {"change", "privacy"} or "change" not in body:
            raise LaunchError(400, "invalid request", "The change was not understood.")
        privacy = body.get("privacy", "full")
        if privacy not in PRIVACY_LEVELS:
            raise LaunchError(400, "invalid request", "privacy is off, semi or full.")
        if self.presence is None or not self.presence.available():
            raise LaunchError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        current = self.settings()
        if current.status == "invalid":
            raise LaunchError(503, "settings unreadable", "The launch settings file could not be read.")
        change = body["change"]
        new = apply_settings_change(current, change, toplevel=lambda p: git_toplevel(self.git, p),
                                    repo_id=lambda p: self.hash_value("launch-repo:" + _norm_path(p)))
        if not needs_hello(change, current, new):
            raise LaunchError(400, "no hello needed", "This change needs no Windows Hello: save it directly.")
        doc = approval_doc(new)
        sha = doc_sha256(doc)
        change_id = str(uuid.uuid4())
        approved = current.approved.doc if current.approved is not None else approval_doc(LaunchSettings())
        summary = settings_summary(current, new, change, privacy, sha, approved)
        with self._lock:
            self._purge_settings_pending()
            if len(self._settings_pending) >= MAX_PENDING:
                raise LaunchError(503, "too many pending", "Too many changes are waiting for Hello. Try again later.")
        nonce = self.presence.issue(SETTINGS_PURPOSE, change_id)
        if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce):
            raise LaunchError(503, "too many pending", "Too many changes are waiting for Hello. Try again later.")
        with self._lock:
            self._settings_pending[change_id] = SettingsChange(change_id, nonce, summary, self.mono(),
                                                               doc_sha256(settings_doc(current)), new, doc, sha)
        return {"ok": True, "change_id": change_id, "nonce": nonce, "summary": summary, "doc_sha256": sha,
                "expires_in_s": PREPARE_TTL_S, "presence": True}

    def _purge_settings_pending(self) -> None:
        now = self.mono()
        for change_id in [k for k, p in self._settings_pending.items() if now - p.created_mono > PREPARE_TTL_S]:
            del self._settings_pending[change_id]

    def commit_settings(self, body) -> tuple[int, dict]:
        try:
            return 200, self._commit_settings(body)
        except LaunchError as error:
            return error.answer()

    def _commit_settings(self, body) -> dict:
        if not isinstance(body, dict) or set(body) != {"change_id", "nonce", "signature"} \
                or not isinstance(body["change_id"], str) or not UUID_RX.fullmatch(body["change_id"]) \
                or not isinstance(body["nonce"], str) or not NONCE_RX.fullmatch(body["nonce"]) \
                or not isinstance(body["signature"], str) or len(body["signature"]) > 2 * MAX_SIGNATURE_BYTES:
            raise LaunchError(400, "invalid request", "The commit was not understood.")
        if self.presence is None or not self.presence.available():
            raise LaunchError(503, "presence unavailable", "Windows Hello is not available to the dashboard yet.")
        change_id, nonce = body["change_id"], body["nonce"]
        with self._lock:
            pending = self._settings_pending.pop(change_id, None)  # single use, whatever happens next
        if pending is None:
            raise LaunchError(409, "unknown change", "That change was not prepared, or was already used.")
        try:
            return self._commit_settings_pending(change_id, nonce, body["signature"], pending)
        except BaseException:
            self.presence.prove(SETTINGS_PURPOSE, change_id, pending.nonce, None, b"")  # the challenge is spent too
            raise

    def _commit_settings_pending(self, change_id: str, nonce: str, signature_b64: str, pending: SettingsChange) -> dict:
        if self.mono() - pending.created_mono > PREPARE_TTL_S:
            raise LaunchError(409, "expired", "That change expired: prepare it again.")
        refused = LaunchError(403, "proof refused", "The Windows Hello proof was not accepted.")
        if not hmac.compare_digest(nonce, pending.nonce):
            self.presence.prove(SETTINGS_PURPOSE, change_id, nonce, None, b"")
            raise refused
        try:
            signature = base64.b64decode(signature_b64, validate=True)
        except (binascii.Error, ValueError):
            signature = None
        if signature is not None and not 0 < len(signature) <= MAX_SIGNATURE_BYTES:
            signature = None
        if not self.presence.prove(SETTINGS_PURPOSE, change_id, nonce, signature,
                                   settings_message(change_id, nonce, pending.doc_sha256)):
            raise refused
        with self._settings_io:  # B8a second review L6: no other change lands between the check and the write
            current = self.settings()
            if current.status == "invalid" \
                    or not hmac.compare_digest(doc_sha256(settings_doc(current)), pending.base_sha256):
                raise LaunchError(409, "settings changed", "The launch settings changed since this change was "
                                                           "prepared: prepare it again.")
            approval = Approval(pending.doc, pending.doc_sha256, change_id, nonce, base64.b64encode(signature).decode())
            new = replace(pending.new, approved=approval, status="file")
            try:
                save_settings(self.settings_path, new, harden=self.harden, check=self.check)
            except (OSError, winsec.NotPrivate, winsec.SecurityError):
                raise LaunchError(500, "settings not saved", "The launch settings could not be saved.") from None
        self._settings_alert = False
        if not new.requests:  # B8c
            self.end_all_requests("requests_off")
        return {"ok": True, **new.limits(), "repos": len(new.repos)}

    # --- B8a: the launch dialog's options (M4) ---------------------------------------------------------------------------------
    def options(self, body) -> tuple[int, dict]:
        try:
            return 200, self._options(body)
        except LaunchError as error:
            return error.answer()

    def _options(self, body) -> dict:
        """The templates at the template ref (ids, titles, models, the params each needs) and, at privacy off, the brief
        NAMES under docs/briefs/ in the launch repo at the base commit. Read only: nothing is prepared."""
        if not isinstance(body, dict) or set(body) - {"repo", "privacy", "base"} or "repo" not in body:
            raise LaunchError(400, "invalid request", "The request was not understood.")
        privacy = body.get("privacy", "full")
        if privacy not in PRIVACY_LEVELS:
            raise LaunchError(400, "invalid request", "privacy is off, semi or full.")
        settings = self.settings()
        repo = settings.repo(body["repo"])
        if repo is None:
            raise LaunchError(400, "unknown repo",
                              "That launch repository is not listed in Settings -> Launch & approvals.")
        source = template_source(self.git, self.dashboard, settings.template_ref, None)
        listing = self.git(self.dashboard, ["ls-tree", "--name-only", "-z", "--end-of-options",
                                            f"{source[1]}:{TEMPLATE_DIR}"])
        names = sorted({n[:-5] for n in listing.out.decode("utf-8", "replace").split("\0")
                        if n.endswith(".json") and TEMPLATE_ID_RX.fullmatch(n[:-5])}) if listing.code == 0 else []
        templates, refused = [], 0
        for template_id in [n for n in names if n != LOOP_PROPOSER][:MAX_TEMPLATES_LISTED]:  # C5b: loops start it
            try:
                t = load_template(self.git, self.dashboard, template_id, source[1])
            except LaunchError:
                refused += 1
                continue
            templates.append({"id": t.id, "title": t.title, "version": t.version, "models": list(t.models),
                              "params": sorted(t.params), "step": t.id if t.id in PIPELINE_STEPS else None,
                              "may_run_commands": t.may_run_commands,
                              "kind": getattr(t, "kind", "agent")})  # B8b: a script has no models
        base = resolve_commit(self.git, Path(repo.path), body.get("base") or "HEAD")
        briefs = None
        if privacy == "off":
            # b9b review R5: the mode and the path only (no object id or type), so an entry costs what --name-only's did
            # plus 7 bytes, and the read cap still holds thousands of briefs (git 2.36+; an older git lists none)
            done = self.git(Path(repo.path), ["ls-tree", "-r", "-z", BRIEF_LISTING_FORMAT, "--end-of-options", base,
                                              "--", "docs/briefs/"])
            entries = done.out.decode("utf-8", "replace").split("\0") if done.code == 0 else []
            # b9b A2: plain files only (mode 100644: no symlink, executable or submodule) and no case twin among them,
            # like brief_blob_ok (which prepare runs on the whole tree)
            plain = [name for mode, tab, name in (e.partition("\t") for e in entries) if tab and mode == "100644"]
            folded = [name.casefold() for name in (e.partition("\t")[2] for e in entries) if name]
            briefs = sorted(n for n in plain if len(n) <= MAX_BRIEF_CHARS and BRIEF_RX.fullmatch(n)
                            and "/../" not in f"/{n}/" and folded.count(n.casefold()) == 1)[:MAX_BRIEFS]
        jobs, refused_jobs = self._job_options(repo, source[1], privacy)  # C1a
        return {"ok": True, "template_ref": source[0], "template_commit": source[1], "templates": templates,
                "refused": refused, "base_commit": base, "briefs": briefs,
                "settings_approved": self.settings_approved(settings), "jobs": jobs, "refused_jobs": refused_jobs}

    def _commit_info(self, repo: Path, commits: list, privacy: str) -> list[dict]:
        """C5b (C1b's follow-up c): per commit choice, in order: whole seconds since its commit time, and its subject line
        at privacy off only (printable ASCII, at most 80 characters; null at semi and full or when unreadable)."""
        now, out = self.wall(), []
        for commit in commits:
            done = self.git(repo, ["show", "-s", "--no-show-signature", "--format=%ct%x00%s", commit, "--"])
            text = done.out.decode("utf-8", "replace") if done.code == 0 else ""
            stamp, _nul, subject = text.partition("\0")
            stamp = stamp.strip()
            subject = subject.strip().split("\n", 1)[0]
            clean = _ascii_line(subject, 80) if privacy == "off" and subject else None
            out.append({"commit": commit, "age_s": max(0, int(now - int(stamp))) if stamp.isdigit() else None,
                        "subject": clean})
        return out

    def _job_options(self, repo: Repo, commit: str, privacy: str = "full") -> tuple[list, int]:
        """C1a: the saved jobs at the template commit (the dashboard's own launch repo only; others get none): each job's
        id, title, version, env, where its code comes from and its params as the dialog shows them (a commit param with
        the commits it may pick). Filled-in params (app_port) are listed without a value: prepare fills them."""
        dashboard = self._is_dashboard(repo.id, repo.path)
        if not dashboard:
            return [], 0
        listing = self.git(self.dashboard, ["ls-tree", "--name-only", "-z", "--end-of-options",
                                            f"{commit}:{saved_jobs.JOBS_DIR}"])
        names = sorted({n[:-5] for n in listing.out.decode("utf-8", "replace").split("\0")
                        if n.endswith(".json") and TEMPLATE_ID_RX.fullmatch(n[:-5])}) if listing.code == 0 else []
        out, refused, commits, info = [], 0, None, None
        for job_id in names[:MAX_TEMPLATES_LISTED]:
            try:
                job = load_job(self.git, self.dashboard, job_id, commit)
            except LaunchError:
                refused += 1
                continue
            params = []
            for p in job.params:
                view = p.view()
                if p.type == "commit":
                    commits = saved_jobs.commit_choices(self.git, Path(repo.path)) if commits is None else commits
                    view["choices"] = list(commits)
                    info = self._commit_info(Path(repo.path), commits, privacy) if info is None else info
                    view["choice_info"] = [dict(i) for i in info]  # C5b (C1b's follow-up c)
                params.append(view)
            if job.special is not None:  # C2: the collector restart: no code of its own runs, so no "where"
                out.append({"id": job.id, "title": job.title, "version": job.version, "env": job.env,
                            "where": "special", "special": job.special, "params": []})
                continue
            out.append({"id": job.id, "title": job.title, "version": job.version, "env": job.env,
                        "where": "worktree" if job.where else "export", "params": params})
        return out, refused

    # --- B8a: pipeline linkage (M1, M3, H7) ----------------------------------------------------------------------------------
    def _owner_of(self, record: Record) -> str | None:
        """The launch whose `worktree add` made this record's worktree: recorded since B8a, else the resume chain's root."""
        if record.worktree_owner:
            return record.worktree_owner
        seen, current = 0, record
        with self._lock:
            while current.resumed_from is not None and seen < MAX_RECORDS:
                current = self._records.get(current.resumed_from)
                if current is None:
                    return None
                seen += 1
        return current.launch_id if current.resumed_from is None else None

    def _resumable(self, launch_id, repo: Repo) -> Record:
        """B7's resume rules plus H7: the worktree is exactly <worktrees root>/<repo id>/mc-<short id of the launch that
        made it>, `git worktree list` in that repo shows it, on the recorded branch. One B7 made inside the repo's
        .claude/worktrees is refused (made by an older version)."""
        with self._lock:
            earlier = self._records.get(launch_id) if isinstance(launch_id, str) else None
        if earlier is None or earlier.status != "ended" or earlier.repo_id != repo.id \
                or earlier.end_reason in ("lost", "error"):  # second review L5: as the UI offers it
            raise LaunchError(409, "cannot resume", "Only an ended launch of this repository can be resumed.")
        if not earlier.worktree or not Path(earlier.worktree).is_dir():
            raise LaunchError(409, "cannot resume", "The earlier launch's worktree is gone.")
        if old_location(earlier.worktree, earlier.repo_path):
            raise LaunchError(409, "old worktree", "That worktree was made by an older version; launch again.")
        owner = self._owner_of(earlier)
        if owner is None or _norm_path(earlier.repo_path) != _norm_path(repo.path) \
                or _norm_path(earlier.worktree) != _norm_path(worktree_for(self.worktrees, repo.id, owner)) \
                or not worktree_listed(self.git, Path(repo.path), earlier.worktree, earlier.branch):
            raise LaunchError(409, "worktree mismatch", "The earlier launch's worktree is not where, or not on the "
                                                        "branch, the launcher made it.")
        if not _config_unchanged(earlier.worktree, earlier.config_sha256):
            raise LaunchError(409, "settings changed", "The earlier launch's worktree project config (.claude/, "
                                                       ".mcp.json) changed since its start, so it won't resume there.")
        with self._lock:  # review L6: one run at a time in a worktree
            if any(r.status in ACTIVE and r.worktree == earlier.worktree for r in self._records.values()):
                raise LaunchError(409, "cannot resume", "A run is already going in that worktree.")
        return earlier

    def _job_gone(self, launch_id: str | None) -> bool:
        """H3: the launch has ended and its named Job is gone (nothing of its process tree can still write)."""
        if launch_id is None:
            return True
        with self._lock:
            record = self._records.get(launch_id)
            if launch_id in self._live or record is None or record.status != "ended":
                return False
        job = self.jobs.open(job_name(launch_id))
        if job is None:
            return True
        self.jobs.close(job)
        return False

    def _child_blocks(self, parent_id: str) -> bool:
        """A step after this launch is going, or ran (a stopped, lost or failed-to-start one may be tried again), or
        any step after it already has a fix round after it (second review L3: that line went on; a new reviewer of the
        old snapshot would start a second, stale one)."""
        children = [r for r in self._records.values() if r.parent_launch == parent_id]
        return any(r.status in ACTIVE or r.end_reason in ("completed", "limit") for r in children) \
            or any(f.parent_launch == c.launch_id and f.step == FIX for c in children for f in self._records.values())

    def _implementer_of(self, record: Record) -> Record | None:
        if record.step == IMPLEMENTER:
            return record
        return next((r for r in self._records.values()
                     if r.pipeline_id == record.pipeline_id and r.step == IMPLEMENTER), None)

    def _link(self, template: Template, parent_id, resume_of, repo: Repo) -> Link:
        """M3: the linkage, derived here from the parent launch (the only link the app sends): the pipeline id (inherited,
        or a new uuid for an implementer), the step (the template id) and the fix round (the parent's, plus 1 for a fix
        round, at most MAX_FIX_ROUNDS). Out-of-order steps are refused."""
        step = template.id
        if parent_id is not None and (not isinstance(parent_id, str) or not UUID_RX.fullmatch(parent_id)):
            raise LaunchError(400, "invalid request", "parent_launch is a launch id.")
        if step not in PIPELINE_STEPS:
            if parent_id is not None:
                raise LaunchError(400, "invalid request", "Only a pipeline step follows a parent launch.")
            if resume_of is None:
                return Link(None, step, 0, None, None, None)
            earlier = self._resumable(resume_of, repo)
            if earlier.template_id != template.id or earlier.step in PIPELINE_STEPS:
                raise LaunchError(409, "cannot resume", "A resume continues a launch of the same template; a pipeline "
                                                        "step is continued through its next step.")
            return Link(None, step, earlier.fix_round, None, None, earlier)
        if resume_of is not None:
            raise LaunchError(400, "invalid request", "A pipeline step is continued through its parent launch.")
        if step == IMPLEMENTER:
            if parent_id is not None:
                raise LaunchError(409, "out of order", "An implementer starts a pipeline: it follows no launch.")
            return Link(str(uuid.uuid4()), step, 0, None, None, None)
        order = LaunchError(409, "out of order", "Steps go implementer, reviewer, fix round, reviewer ... checks.")
        if parent_id is None:
            raise order
        with self._lock:
            parent = self._records.get(parent_id)
            if parent is None or parent.repo_id != repo.id or parent.pipeline_id is None:
                raise LaunchError(409, "unknown parent", "That launch is not a step of a pipeline in this repository.")
            if parent.status != "ended" or parent_id in self._live:
                raise LaunchError(409, "parent running", "The launch it follows has not ended.")
            if parent.step not in {REVIEWER: (IMPLEMENTER, FIX), FIX: (REVIEWER,), CHECKS: (REVIEWER,)}[step]:
                raise order
            implementer = self._implementer_of(parent)
            if implementer is None or implementer.repo_id != repo.id or implementer.status != "ended":
                raise LaunchError(409, "unknown parent", "That pipeline's implementer launch is not known.")
            if self._child_blocks(parent_id):
                raise LaunchError(409, "step running", "A step after that launch is already going or done.")
            target = self._records.get(parent.parent_launch) if step == FIX else None
        if step == REVIEWER:
            if parent.snapshot_commit is None:  # (SG fix round M1: the plain reason when a nested repo stopped it)
                nested = bool(parent.worktree) and os.path.isdir(parent.worktree) \
                    and nested_repo(self.git, parent.worktree) is True
                raise LaunchError(409, "no snapshot", NESTED_REPO_REFUSAL if nested
                                  else "That launch left no snapshot to review.")
            if not self._job_gone(parent_id):  # H3: the implementer's tree is gone before its reviewer starts
                raise LaunchError(409, "parent running", "The launch it follows still has processes running.")
            return Link(parent.pipeline_id, step, parent.fix_round, parent, implementer, None)
        if step == FIX:
            if parent.verdict not in ("changes", "fail"):  # (review L1: as the next step offers it)
                raise LaunchError(409, "no verdict", "That review asked for no changes to fix.")
            if parent.fix_round + 1 > MAX_FIX_ROUNDS:
                raise LaunchError(409, "fix round cap", f"At most {MAX_FIX_ROUNDS} fix rounds in a pipeline.")
            if parent.report_exists is not True:
                raise LaunchError(409, "no report", "That review wrote no report.")
            # M1: a fix round resumes the implementer line the reviewer reviewed (the implementer, or the fix round
            # that continued it), in the same pipeline and repo; never a reviewer's session or another pipeline's
            if target is None or target.step not in (IMPLEMENTER, FIX) or target.pipeline_id != parent.pipeline_id \
                    or self._owner_of(target) != implementer.launch_id:
                raise order
            return Link(parent.pipeline_id, step, parent.fix_round + 1, parent, implementer,
                        self._resumable(target.launch_id, repo))
        if parent.verdict != "pass":
            raise LaunchError(409, "not passed", "Stage-end checks follow a passing review.")
        return Link(parent.pipeline_id, step, parent.fix_round, parent, implementer, None)

    def _pipeline_values(self, template: Template, link: Link, diff_base: str | None, base: str) -> dict:
        """M1's typed launch placeholders and B8a's auto ones, each checked against the step (a template that names one its
        step doesn't have is refused, never rendered empty)."""
        used = template.placeholders
        found = {
            "implementer_launch": link.implementer.launch_id if link.implementer is not None
            and link.implementer.step == IMPLEMENTER and link.implementer.status == "ended"
            and link.implementer.pipeline_id == link.pipeline_id else None,
            "reviewer_launch": link.parent.launch_id if link.parent is not None and link.parent.step == REVIEWER
            and link.parent.status == "ended" and link.parent.pipeline_id == link.pipeline_id else None,
            "diff_base": diff_base if link.step == REVIEWER else None,
            "snapshot": base if link.step == REVIEWER else None,
            "review_report": REVIEW_REPORT if link.step == FIX else None,
            "review_brief": REVIEW_BRIEF if link.step == REVIEWER else None,
            "implementer_report": link.implementer.report_path if link.step == FIX and link.implementer is not None
            else None,
            "fix_round": str(link.fix_round),
        }
        for name, value in found.items():
            if name in used and value is None:
                raise TemplateError("The template uses a launch placeholder this step does not have.")
        return {name: value or "" for name, value in found.items()}

    def _pipeline_lines(self, link: Link, earlier: Record | None, session_id: str, carried: Mapping,
                        diff_base: str | None, base: str, launch_id: str) -> tuple:
        lines = []
        if link.pipeline_id is not None:
            lines.append(f"Pipeline: {link.pipeline_id}; step: {link.step}; fix round: {link.fix_round}")
            lines.append(f"Follows launch: {link.parent.launch_id} ({link.parent.step})" if link.parent is not None
                         else "Follows launch: none (this starts the pipeline)")
        if link.step == REVIEWER:
            lines.append(f"Reviews: {diff_base} .. {base} (the launcher writes the diff to {REVIEW_PATCH})")
            lines.append(f"Writes only: {VERDICT_FILE} and {REVIEW_REPORT} (its verdict is the agent's own claim)")
        if link.step == FIX and link.parent is not None:
            source = worktree_label(link.parent.repo_id, self._owner_of(link.parent) or link.parent.launch_id)
            counts = link.parent.findings or {}
            lines.append(f"Reads a report written by an agent: {REVIEW_REPORT} (copied from {source}/{REVIEW_REPORT})")
            lines.append(f"Review verdict (the reviewer agent's claim): {link.parent.verdict}; findings high "
                         f"{counts.get('high', 0)}, medium {counts.get('medium', 0)}, low {counts.get('low', 0)}")
            lines.append(f"Reports: fix-result-{short_id(launch_id)}.json (fixed and skipped counts, the agent's claim)")
        if earlier is not None:  # H7: at every privacy level
            lines.append("Worktree: " + worktree_label(earlier.repo_id, self._owner_of(earlier) or earlier.launch_id))
            lines.append(f"Session: continues {earlier.session_id} in a new session {session_id}")
            lines.append(f"Parent launch: {earlier.launch_id}")
        if earlier is not None or link.parent is not None:  # M1: every later step shows what it carries
            lines.append("Carried params: " + (", ".join(f"{k}={v}" for k, v in sorted(carried.items())) or "none"))
        return tuple(lines)

    def _claim_paths(self, record: Record) -> list[Path]:
        if not record.worktree:
            return []
        if record.step == REVIEWER:
            return [Path(record.worktree) / VERDICT_FILE, Path(record.worktree) / REVIEW_REPORT]
        if record.step == FIX:
            return [Path(record.worktree) / f"fix-result-{short_id(record.launch_id)}.json"]
        return []

    def _step_facts(self, record: Record, reason: str) -> dict:
        """At a step's end: an implementer or fix round's worktree is committed as a snapshot (H4); a reviewer's verdict
        file and a fix round's result file are read strictly (H3, M2) as the agent's claims. Reads only fields fixed at
        the start, so it may run outside the lock (tick); the result is applied under it."""
        facts: dict = {}
        if record.step in (IMPLEMENTER, FIX) and reason in ("completed", "stopped", "limit") and record.worktree \
                and record.branch and os.path.isdir(record.worktree):
            facts["snapshot_commit"] = take_snapshot(self.git, record.worktree, record.branch, record.launch_id)
        if record.step == REVIEWER and reason not in ("error", "stopped") and record.worktree:  # (2nd review L3)
            facts["verdict"] = read_claim(Path(record.worktree) / VERDICT_FILE, record.started_fs, parse_verdict)
        if record.step == FIX and reason != "error" and record.worktree:
            facts["fix"] = read_claim(self._claim_paths(record)[0], record.started_fs, parse_fix)
        return facts

    def _apply_step_facts(self, record: Record, facts: dict) -> None:
        if facts.get("failed"):  # the step's end failed outright: no snapshot, no claim believed
            facts = {"snapshot_commit": None} if record.step in (IMPLEMENTER, FIX) else {}
            if record.step == REVIEWER:
                facts["verdict"] = ("invalid", None)
            if record.step == FIX:
                facts["fix"] = ("invalid", None)
        if "snapshot_commit" in facts:
            record.snapshot_commit = facts["snapshot_commit"]
            self.counts["snapshot_errors"] += record.snapshot_commit is None
        if "verdict" in facts:
            record.verdict, record.findings = facts["verdict"]
        if "fix" in facts:
            record.fix_status, counts = facts["fix"]
            record.fixed, record.skipped = (counts["fixed"], counts["skipped"]) if counts else (None, None)

    def _next_step(self, record: Record) -> dict | None:
        """The step "Next step" pre-fills for an ended pipeline launch (nothing auto-launches), or None."""
        if record.status != "ended" or record.pipeline_id is None or self._child_blocks(record.launch_id):
            return None
        if record.step in (IMPLEMENTER, FIX) and record.snapshot_commit:
            return {"template_id": REVIEWER, "parent_launch": record.launch_id}
        if record.step == REVIEWER and record.verdict in ("changes", "fail") and record.report_exists \
                and record.fix_round < MAX_FIX_ROUNDS:
            return {"template_id": FIX, "parent_launch": record.launch_id}
        if record.step == REVIEWER and record.verdict == "pass" and self._is_dashboard(record.repo_id, record.repo_path):
            return {"template_id": CHECKS, "parent_launch": record.launch_id}  # B8b (L5: the dashboard's repo only)
        return None

    # --- B8b: the stage-end checks (docs/briefs/s4-b8b-scores.md; its "Draft 2: binding changes" win) ----------------------
    # A script launch: after a passing review in the dashboard's own launch repo (L5), a FRESH worktree at the snapshot that
    # review reviewed runs the template's commands one after another (install, pytest, verify, e2e), each an absolute
    # program from the toolchain (H1, H3), with an environment built new from an allowlist (H4), all in one named Job. The
    # driver is tick (no thread of its own): a command's exit starts the next; its own timeout, an output past the cap, Stop
    # and the wall limit terminate the job. Counts come from each check's output tail (the run's own output, M8). The
    # allowlists cover the top-level programs only: the agent-written code under test can run anything.
    def _is_dashboard(self, repo_id: str, repo_path: str) -> bool:
        """L5: the launch repo is the dashboard's own checkout, by id (the salted hash of its path) and by path."""
        mine = _norm_path(str(self.dashboard))
        return repo_id == self.hash_value("launch-repo:" + mine) and _norm_path(repo_path) == mine

    def _held_slots(self) -> set:
        """(lock held) The dev-server slots live launches hold (their params' slot)."""
        return {r.params.get("slot") for r in self._records.values()
                if r.status in ACTIVE and isinstance(r.params.get("slot"), int)}

    def _prepare_checks(self, body: dict, settings: LaunchSettings, repo: Repo, request: "LaunchAsk | None") -> dict:
        if "model" in body:
            raise LaunchError(400, "invalid model", "Stage-end checks run no model.")
        privacy = body.get("privacy", "full")
        if privacy not in PRIVACY_LEVELS:
            raise LaunchError(400, "invalid request", "privacy is off, semi or full.")
        if body.get("base") is not None or body.get("resume_from") is not None:
            raise LaunchError(400, "invalid request", "Stage-end checks start at the snapshot the passing review "
                                                      "reviewed.")
        if not self._is_dashboard(repo.id, repo.path):
            raise LaunchError(409, "not the dashboard", "Stage-end checks run only in the dashboard's own launch repo.")
        if self.toolchain is None:
            raise LaunchError(503, "no toolchain", "The stage-end checks' programs are not available here.")
        try:
            tools = self.toolchain()
        except stage_checks.ToolchainError as error:
            raise LaunchError(503, "no toolchain", error.message) from None
        source = template_source(self.git, self.dashboard, settings.template_ref, body.get("template_commit"))
        template = load_template(self.git, self.dashboard, CHECKS, source[1])
        if not isinstance(template, stage_checks.ScriptTemplate):
            raise TemplateError("The stage-end checks template is not a script.")
        pinned = body.get("template_version")
        if pinned is not None and (not isinstance(pinned, str) or not SHA256_RX.fullmatch(pinned)
                                   or not hmac.compare_digest(pinned, template.version)):
            raise LaunchError(409, "version mismatch", "The template at that ref is not the version asked for.")
        if body["params"] != {}:
            raise LaunchError(400, "invalid params", "Stage-end checks take no params.")
        need = template.timeout_total + stage_checks.WALL_MARGIN_S
        if need > settings.wall_s:  # M8: never started knowing the wall limit would cut it
            raise LaunchError(409, "wall too short", f"The commands' timeouts ({template.timeout_total} s) plus "
                                                     f"{stage_checks.WALL_MARGIN_S} s are more than the wall limit "
                                                     f"({settings.wall_s} s): raise it in Settings -> Launch & approvals.")
        link = self._link(template, body.get("parent_launch"), None, repo)  # a passing reviewer of a pipeline (B8a)
        base = resolve_commit(self.git, Path(repo.path), link.parent.base_commit)  # the snapshot the review reviewed
        with self._lock:
            held = self._held_slots()
        slot = stage_checks.pick_slot(held, self.port_free)
        if slot is None:
            raise LaunchError(409, "no free slot", "Every dev-server slot is held or its ports are taken.")
        launch_id = str(uuid.uuid4())
        short = short_id(launch_id)
        branch = f"mc/{CHECKS}-{short}"
        worktree = worktree_for(self.worktrees, repo.id, launch_id)
        if os.path.lexists(worktree):
            raise LaunchError(409, "worktree exists", "A worktree with that name already exists.")
        temp = self.folder / f"{CHECKS_DIR_PREFIX}{launch_id}"
        commands = [(c, stage_checks.resolve_argv(c, tools)) for c in template.commands]
        try:
            for _, argv in commands:
                stage_checks.check_resolved(argv, tools, str(self.worktrees))
        except stage_checks.ToolchainError as error:
            raise LaunchError(409, "template refused", error.message) from None
        env = os.environ if self.env is None else self.env
        last = self._last_versions.get(template.id)
        changed = "first launch" if last is None else ("no" if last == template.version else f"yes (was {last[:12]})")
        script_id = str(uuid.uuid4())
        vite, demo = stage_checks.ports_of(slot)
        shown = lambda text: stage_checks.display(text, env, privacy)  # noqa: E731 - paths: by variable at semi/full
        lines = [
            f"Template: {template.title} ({template.id}), version {template.version[:12]}; a script, no model",
            *_about_lines(template),
            f"Template source: {source[0]} @ {source[1][:12]}",
            f"Changed since last launch: {changed}",
            "Runs code from the worktree (any-command class): the code under test is agent-written and can run "
            "anything you can",
            f"Repository: {repo.name} (id {repo.id}), the dashboard's own launch repo",
            f"Base commit: {base} (the snapshot the passing review reviewed)",
            f"Worktree: {shown(worktree)} (a new worktree, branch {branch})",
            *self._pipeline_lines(link, None, script_id, {}, None, base, launch_id),
        ]
        for i, (command, argv) in enumerate(commands, 1):
            what = f"check {command.check}" if command.check else "setup: a failure skips the rest"
            lines.append(f"Command {i} ({command.name}; {what}; in {command.cwd}; timeout {command.timeout_s} s):")
            lines.append("  > " + " ".join(shown(a) for a in argv))
        lines += [
            f"Programs: python {shown(tools.python)}; node {shown(tools.node)}; git {shown(tools.git)}; "
            f"pnpm {' '.join(shown(a) for a in tools.pnpm)}",
            f"Environment: built new from an allowlist (tool folders, the Windows folder, a temp home); "
            f"PLAYWRIGHT_BROWSERS_PATH {shown(tools.browsers)}; CI=1",
            "The allowlists cover only the top-level programs above, not what the code under test runs",
            f"Dev-server slot: {slot} (Vite {vite}, demo {demo}); another free slot is picked at start if taken",
            f"Time: the commands' timeouts {template.timeout_total} s plus {stage_checks.WALL_MARGIN_S} s; wall limit "
            f"{settings.wall_s} s; at most {settings.max_runs} launched runs at once (this one counts)",
            "Counts: parsed from the run's own output (a bounded tail, deleted after parsing); a check passes on exit 0",
        ]
        if any(len(line) > 300 for line in lines):  # never a cut line: every resolved argv is shown whole
            raise LaunchError(409, "template refused", "A command is too long to show in the summary.")
        summary = "\n".join(_ascii_line(line, 300) for line in lines)
        if request is not None:  # B8c: the request's section leads (its digest binds it), then the full summary
            summary = "\n".join([*self._request_lines(request, privacy, Path(repo.path)), summary])
        record = Record(launch_id=launch_id, run_id=schema.make_run_id(schema.AGENT_KIND_SCRIPT, script_id),
                        session_id=script_id, template_id=template.id, template_version=template.version,
                        repo_id=repo.id, repo_path=repo.path, worktree=worktree, branch=branch, base_commit=base,
                        model="", permission_mode="", may_run_commands=True, max_turns=0, wall_s=settings.wall_s,
                        params={"slot": slot}, fix_round=link.fix_round, pipeline_id=link.pipeline_id, step=CHECKS,
                        parent_launch=link.parent.launch_id, worktree_owner=launch_id, kind="script")
        plan = ScriptPlan(tuple((c.name, c.check, tuple(argv), c.cwd, c.timeout_s, c.argv)
                                for c, argv in commands), tools, str(temp))
        live = self.presence is not None and self.presence.available()
        nonce = self.presence.issue(PURPOSE, launch_id) if live else secrets.token_hex(16)
        if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce):
            raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
        with self._lock:
            self._purge_pending()
            if len(self._pending) >= MAX_PENDING:
                raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
            self._pending[launch_id] = Pending(launch_id, nonce, summary, self.mono(), record, [], b"", False, "",
                                               template.id, template.version, repos_digest_of(settings),
                                               request_id=request.request_id if request is not None else None,
                                               script=plan)
            self.counts["prepared"] += 1
        return {"ok": True, "launch_id": launch_id, "nonce": nonce, "summary": summary,
                "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                "expires_in_s": PREPARE_TTL_S, "may_run_commands": True, "presence": live}

    # --- C1a: saved jobs (docs/v5-stage5-1-plan.md section 3; docs/briefs/s5-c1a-jobs.md) -----------------------------------
    # A job is a script launch on the checks' path (the same driver, toolchain, job object, kill-on-close, never re-adopted),
    # read from pipeline-templates/jobs/ at the template ref. Its code is a git archive export of the dashboard at that
    # ref (checked file by file against the tree), or, for a `where` job, a fresh worktree at a picked commit. Typed params
    # only; app_port is filled from the app's own signed prepare; computed timeouts must fit the wall limit.
    def _prepare_job(self, body: dict, request: "LaunchAsk | None", app_port) -> dict:
        if set(body) - JOB_PREPARE_KEYS or not JOB_PREPARE_REQUIRED <= set(body):
            raise LaunchError(400, "invalid request", "A job's launch takes a job id, a repo, params and privacy only.")
        privacy = body.get("privacy", "full")
        if privacy not in PRIVACY_LEVELS:
            raise LaunchError(400, "invalid request", "privacy is off, semi or full.")
        settings = self.settings()
        if self.presence is not None and self.presence.available():
            self._require_approved(settings)  # B8a H1, as every launch
        with self._lock:
            self._purge_pending()
            if MAX_PENDING <= len(self._pending):
                raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
        repo = settings.repo(body["repo"])
        if repo is None:
            raise LaunchError(400, "unknown repo",
                              "That launch repository is not listed in Settings -> Launch & approvals.")
        dashboard = self._is_dashboard(repo.id, repo.path)
        if not dashboard:
            raise LaunchError(409, "not the dashboard", "Saved jobs run only in the dashboard's own launch repo.")
        source = template_source(self.git, self.dashboard, settings.template_ref, body.get("template_commit"))
        job = load_job(self.git, self.dashboard, body["job_id"], source[1])
        pinned = body.get("template_version")
        if pinned is not None and (not isinstance(pinned, str) or not SHA256_RX.fullmatch(pinned)
                                   or not hmac.compare_digest(pinned, job.version)):
            raise LaunchError(409, "version mismatch", "The job at that ref is not the version asked for.")
        if job.special == saved_jobs.SPECIAL_RESTART:  # C2: the collector restart (no slot, no toolchain, no params)
            return self._prepare_restart(job, source, repo, privacy, body["params"], request)
        with self._lock:
            if self.active_count() >= settings.max_runs:
                raise LaunchError(409, "limit reached",
                                  f"At most {settings.max_runs} launched runs at once: stop one or wait.")
        if self.toolchain is None:
            raise LaunchError(503, "no toolchain", "The jobs' programs are not available here.")
        node_tools = saved_jobs.needs_node_tools(job)  # C2b: the store and the browsers only for pnpm or node
        try:
            tools = self.toolchain(need_store=node_tools, need_browsers=node_tools)
        except stage_checks.ToolchainError as error:
            raise LaunchError(503, "no toolchain", error.message) from None
        repo_path = Path(repo.path)
        try:
            values = saved_jobs.validate_params(job, body["params"],
                                                lambda: saved_jobs.commit_choices(self.git, repo_path))
        except saved_jobs.JobError as error:
            raise LaunchError(400, error.error, error.message) from None
        for p in job.params:
            if p.type == "app_port":  # plan 3.5 (C0 d): only from the app's own signed request, checked by signed health
                try:  # (review R4: a failed lookup is "no port", never a handler error)
                    port = app_port() if app_port is not None else None
                except Exception:  # noqa: BLE001
                    port = None
                if type(port) is not int or not 0 < port < 65536:
                    raise LaunchError(409, "no app port", saved_jobs.NO_PORT)
                values[p.name] = port
        if job.where is None:  # the export's pre-checks (its tree, its attributes) refuse here, with a sentence
            try:
                entries = saved_jobs.list_tree(self.git, self.dashboard, source[1], saved_jobs.EXPORT_PATHS)
                saved_jobs.attributes_refusal(self.git, self.dashboard, source[1], saved_jobs.EXPORT_PATHS, entries)
            except saved_jobs.JobError as error:
                raise LaunchError(409, "export refused", error.message) from None
        seconds = saved_jobs.timeouts(job, values)
        refusal = saved_jobs.wall_refusal(sum(seconds), settings.wall_s)
        if refusal is not None:  # plan 3.1, review M2: never started knowing the wall limit would cut it
            raise LaunchError(409, refusal.error, refusal.message)
        launch_id = str(uuid.uuid4())
        short = short_id(launch_id)
        temp = self.folder / f"{JOB_DIR_PREFIX}{launch_id}"
        if job.where is not None:
            commit, branch = values[job.where], f"mc/{job.id}-{short}"
            root = worktree_for(self.worktrees, repo.id, launch_id)
            if os.path.lexists(root):
                raise LaunchError(409, "worktree exists", "A worktree with that name already exists.")
        else:
            commit, branch, root = source[1], "", str(temp / "code")
        out_files = tuple(str(temp / "out" / f"summary-{i}.json") if "{out_file}" in c.argv[1:] else None
                          for i, c in enumerate(job.commands))
        commands = []
        for i, c in enumerate(job.commands):
            argv = saved_jobs.resolve_argv(c, tools, {**values, "out_file": out_files[i] or ""})
            commands.append((c, argv, seconds[i]))
        try:
            for _, argv, _s in commands:
                stage_checks.check_resolved(argv, tools, str(self.worktrees))
        except stage_checks.ToolchainError as error:
            raise LaunchError(409, "template refused", error.message) from None
        env = os.environ if self.env is None else self.env
        last = self._last_versions.get(job.id)
        changed = "first launch" if last is None else ("no" if last == job.version else f"yes (was {last[:12]})")
        shown = lambda text: stage_checks.display(text, env, privacy)  # noqa: E731 - paths: by variable at semi/full
        lines = [
            f"Job: {job.title} ({job.id}), version {job.version[:12]}; a saved job, no model",
            *_about_lines(job),
            f"Template source: {source[0]} @ {source[1][:12]}",
            f"Changed since last launch: {changed}",
            f"Repository: {repo.name} (id {repo.id}), the dashboard's own launch repo",
        ]
        if job.where is None:  # plan 3.1/3.2: a real job runs only from the export, never the working tree
            lines.append(f"Code: the dashboard's committed code at {commit}, exported blob by blob (each checked against "
                         f"the commit, read-only) into a private folder (deleted at the end); never the working tree")
            lines.append(f"Folder: {shown(root)}")
        else:
            lines += [f"Code: a new worktree at commit {commit} (branch {branch}); the code under test is that commit's "
                      f"and can run anything you can (any-command class)",
                      f"Worktree: {shown(root)} (it and its branch stay after the run, like every launch's)"]
        if job.env == "real":
            lines.append("Environment: real. Runs with your real profile: it can read the app secret (USERPROFILE, "
                         "LOCALAPPDATA and APPDATA are yours; the rest is built new from an allowlist)")
            lines.append("The interpreter and its packages (the venv below) are not pinned by any commit")
        else:
            lines.append("Environment: sandbox, built new from an allowlist (tool folders, the Windows folder, a temp "
                         "home)")
        words = []
        for p in job.params:
            if p.type == "app_port":
                words.append(f"{p.name} {values[p.name]} (the app's port: found from its own signed request, checked "
                             f"with a signed health answer)")
            else:
                words.append(f"{p.name} {saved_jobs.text_of(values[p.name])}")
        lines.append("Params: " + ("; ".join(words) if words else "none"))
        for i, (c, argv, s) in enumerate(commands, 1):
            what = f"check {c.check}" if c.check else "setup: a failure skips the rest"
            lines.append(f"Command {i} ({c.name}; {what}; in {c.cwd}; timeout {s} s = {c.timeout.words()}):")
            lines.append("  > " + " ".join(shown(a) for a in argv))
        lines += [
            f"Programs: python {shown(tools.python)}; node {shown(tools.node)}; git {shown(tools.git)}; "
            f"pnpm {' '.join(shown(a) for a in tools.pnpm)}",
            "The allowlists cover only the top-level programs above, not what they run",
            f"Time: the commands' timeouts {sum(seconds)} s plus {stage_checks.WALL_MARGIN_S} s; wall limit "
            f"{settings.wall_s} s; at most {settings.max_runs} launched runs at once (this one counts)",
            "Results: exit codes, counts and the job's summary file (allowlisted numbers only, read then deleted); "
            "output is never kept",
        ]
        if max(map(len, lines)) > 300:  # never a cut line: every resolved argv is shown whole
            raise LaunchError(409, "template refused", "A command is too long to show in the summary.")
        summary = "\n".join(_ascii_line(line, 300) for line in lines)
        if request is not None:  # B8c: the request's section leads (its digest binds it), then the full summary
            summary = "\n".join([*self._request_lines(request, privacy, repo_path), summary])
        script_id = str(uuid.uuid4())
        job_facts = {"id": job.id, "env": job.env, "where": "worktree" if job.where else "export",
                     "params": saved_jobs.event_params(job, values), "summary": None, "summary_state": None,
                     "limit_s": sum(seconds)}  # 5.3 E2b item 4: the job's own limit (its commands' computed timeouts)
        record = Record(launch_id=launch_id, run_id=schema.make_run_id(schema.AGENT_KIND_SCRIPT, script_id),
                        session_id=script_id, template_id=job.id, template_version=job.version, repo_id=repo.id,
                        repo_path=repo.path, worktree=root, branch=branch, base_commit=commit, model="",
                        permission_mode="", may_run_commands=True, max_turns=0, wall_s=settings.wall_s,
                        worktree_owner=launch_id if job.where else None, kind="script", job=job_facts)
        plan = ScriptPlan(tuple((c.name, c.check, tuple(argv), c.cwd, s, c.argv) for c, argv, s in commands), tools,
                          str(temp), JobPlan(job.id, job.env, commit, job.where is not None, out_files,
                                  tuple(values[p.name] for p in job.params if p.type == "app_port")))
        live = self.presence is not None and self.presence.available()
        nonce = self.presence.issue(PURPOSE, launch_id) if live else secrets.token_hex(16)
        if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce):
            raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
        with self._lock:
            self._purge_pending()
            if MAX_PENDING <= len(self._pending):
                raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
            self._pending[launch_id] = Pending(launch_id, nonce, summary, self.mono(), record, [], b"", False, "",
                                               job.id, job.version, repos_digest_of(settings),
                                               request_id=request.request_id if request is not None else None,
                                               script=plan)
            self.counts["prepared"] += 1
        return {"ok": True, "launch_id": launch_id, "nonce": nonce, "summary": summary,
                "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                "expires_in_s": PREPARE_TTL_S, "may_run_commands": True, "presence": live}

    def _job_start(self, pending: Pending) -> None:
        """(the start thread) The job's private folder, its code (the export at the ref, checked against the tree; or a
        fresh worktree at the picked commit), its environment, the job object, then the first command. Any failure ends
        the launch as "error" and deletes the folder."""
        record, plan = pending.record, pending.script
        job = plan.job
        try:
            temp = Path(plan.temp)
            temp.mkdir()  # inherits the private launch folder's ACL
            for name in (*stage_checks.TEMP_DIRS, "out"):
                (temp / name).mkdir()
            if job.worktree:
                self._ensure_worktrees(Path(record.worktree).parent)
                done = self.git(Path(record.repo_path), ["-c", "core.hooksPath=", "worktree", "add", "-b", record.branch,
                                                         record.worktree, record.base_commit])
                if done.code != 0:
                    raise LaunchError(500, "worktree", refusal_of(done) or "The worktree could not be created.")
            else:
                saved_jobs.export_tree(self.git, self.dashboard, job.commit, saved_jobs.EXPORT_PATHS,
                                       Path(record.worktree))
            env = saved_jobs.build_env(job.env, plan.tools, temp, os.environ if self.env is None else self.env)
            with self._lock:
                if record.stop_by is not None:  # a Stop before anything ran: the folder goes with the launch
                    self._finish(record, "stopped", None)
                    saved_jobs.remove_tree(plan.temp)
                    if os.path.lexists(plan.temp):
                        self._undeleted_dirs.add(str(plan.temp))
                    return
            if self._breakaway is None:
                self._breakaway = self.jobs.breakaway()
            handle = self.jobs.create(job_name(record.launch_id), named=False)  # never reopened, so anonymous
            try:
                self.jobs.kill_on_close(handle)  # a collector crash ends the tree too (it could never be adopted)
            except Exception:
                self.jobs.close(handle)
                raise
            with self._lock:
                self._live[record.launch_id] = Live(handle, None)
                self._scripts[record.launch_id] = ScriptState(plan, env)
                record.status = "running"
                record.started_fs = self.fs_time()
                self._save_state()
            self._emit_built(lambda: [self._launched_event(record), *self._script_start_events(record)])
            self._script_spawn(record)
        except Exception:  # noqa: BLE001 - any failure before the run is going ends it as "error" (type only)
            with self._lock:
                if record.status != "ended":
                    self._emit_built(lambda: [self._launched_event(record)])
                    self._finish(record, "error", None)
                if record.launch_id not in self._scripts and os.path.lexists(plan.temp):  # never handed to a run
                    saved_jobs.remove_tree(plan.temp)
                    if os.path.lexists(plan.temp):
                        self._undeleted_dirs.add(str(plan.temp))

    # --- C2: the collector restart (docs/v5-stage5-1-plan.md section 3.4; docs/briefs/s5-c2-collector-restart.md) ------------
    # A special saved job: no commands, no params. Prepare refuses while anything would be killed by the collector's exit
    # (script runs, jobs, loop evals: kill-on-close, never re-adopted; and any launch still starting), while the logon task
    # is not registered and current, C2b: while autostart's restart task is missing or out of date, and, in a collector
    # whose job allows no breakaway (the logon task started it), while any launched run lives (it shares the task's job).
    # Commit checks it all again, records the restart as "handed", writes the request file (fixed values the collector
    # made: never a value from a request) and runs the restart task, so Task Scheduler starts core/agents/restart_helper.py
    # outside the collector's job (one path for every case: no breakaway spawn any more), then asks the collector to shut
    # down through its normal path. The next collector re-adopts the handed record, reads the helper's result file and
    # emits job.result on the run ("Restarted: ok, 14 s").
    def _restart_blockers(self) -> int:
        """(lock held) The runs a restart would stop: every active kill-on-close run (scripts and jobs; a loop eval is a
        script run too) and every launch still starting (its start thread dies with the collector). Running `claude -p`
        launches don't count: their named jobs outlive the collector and are re-adopted."""
        return sum(1 for r in self._records.values() if r.restart is None and r.status in ACTIVE
                   and (r.kind in KILL_ON_CLOSE_KINDS or r.status == "starting")) \
            + self.loops.restart_blockers()  # C5b fix round M-a: live loop evals and starting proposers

    def _nested_runs(self) -> int:
        """(lock held) C2b: the live runs a restart's blockers leave out (running `claude -p` launches) that were started
        inside the logon task's job (by a collector whose job allows no breakaway: this one or, re-adopted, an earlier
        one). They keep the task's instance Running after the collector exits, so the logon task's /Run would be ignored
        (IgnoreNew). Runs re-adopted from a collector in another job (or none) are not in this one and don't count.
        Fix round: running loop proposers too (loops.nested_count), and a record saved before C2b (unknown: None)
        counts in every collector (it may have been launched in a task's job: refusing until it ends is the safe side,
        once, at the upgrade)."""
        return sum(1 for r in self._records.values() if r.status in ACTIVE and r.status != "starting"
                   and r.restart is None and r.kind not in KILL_ON_CLOSE_KINDS and r.in_task_job is not False) \
            + self.loops.nested_count()

    def _restart_under_way(self) -> bool:
        """(lock held) A restart is starting or handed to the helper (its collector is about to go, or has gone)."""
        return any(r.restart is not None and r.status in ACTIVE for r in self._records.values())

    def _restarting_here(self) -> bool:
        """(lock held) Fix round M-a: THIS process handed a restart to a helper and it has not ended (a restart re-adopted
        from the collector before blocks only a second restart, never other launches)."""
        record = self._records.get(self._handed_here) if self._handed_here is not None else None
        return record is not None and record.status in ACTIVE

    def _restart_check(self, hooks: "restart_helper.Hooks") -> "RestartPlan":
        """The plan's refusals, each one plain sentence (a restart already under way first); else the values the helper
        gets through the request file, built from the collector's own values only."""
        with self._lock:
            if self._restart_under_way() or (self._last_handoff is not None
                                             and self.mono() - self._last_handoff < RESTART_WAIT_S):  # fix round L-b
                raise LaunchError(409, "restart under way", RESTART_UNDER_WAY)
            blockers = self._restart_blockers()
        if blockers:
            raise LaunchError(409, "runs would stop", restart_blocked_text(blockers))
        if not getattr(hooks, "default_setup", True):  # fix round 6: the task would bring it back on other settings
            raise LaunchError(409, "own setup", OWN_SETUP)
        try:
            status = hooks.status()
        except Exception:  # noqa: BLE001 - an unreadable task is not a registered and current one
            status = None
        task = getattr(status, "name", None)
        # C2b: the logon task alone here (an older setup with only the logon task gets the restart task's sentence below)
        if getattr(status, "error", "unknown") is not None or getattr(status, "registered", None) is not True \
                or getattr(status, "logon_current", None) is not True or not isinstance(task, str) \
                or not restart_helper.TASK_RX.fullmatch(task):
            raise LaunchError(409, "autostart off", AUTOSTART_OFF)
        restart_task = getattr(status, "restart_name", None)
        if getattr(status, "restart_current", None) is not True or not isinstance(restart_task, str) \
                or not restart_helper.RESTART_TASK_RX.fullmatch(restart_task) or restart_task[-12:] != task[-12:]:
            raise LaunchError(409, "restart task", RESTART_TASK_STALE)
        try:
            pid, created = hooks.me()
        except Exception:  # noqa: BLE001
            pid = created = None
        if type(pid) is not int or pid <= 0 or type(created) is not int or created <= 0:
            raise LaunchError(503, "restart unavailable", RESTART_UNAVAILABLE)
        with self._lock:  # C2b: runs started in the task's job keep it Running (whatever this collector's own job)
            nested = self._nested_runs()
        if nested:
            raise LaunchError(409, "runs keep the task", restart_nested_text(nested))
        argv = restart_helper.task_argv(hooks.pythonw)
        return RestartPlan(tuple(argv), task, pid, created, restart_task, str(hooks.result_path), int(hooks.port))

    def _prepare_restart(self, job, source: tuple, repo: "Repo", privacy: str, params, request) -> dict:
        if params != {}:
            raise LaunchError(400, "invalid params", "The params do not match the job's params.")
        hooks = self.restart
        if hooks is None:
            raise LaunchError(503, "restart unavailable", RESTART_UNAVAILABLE)
        plan = self._restart_check(hooks)
        settings = self.settings()
        env = os.environ if self.env is None else self.env
        shown = lambda text: stage_checks.display(text, env, privacy)  # noqa: E731 - paths: by variable at semi/full
        last = self._last_versions.get(job.id)
        changed = "first launch" if last is None else ("no" if last == job.version else f"yes (was {last[:12]})")
        lines = [
            f"Job: {job.title} ({job.id}), version {job.version[:12]}; a dashboard job, no model",
            *_about_lines(job),
            f"Template source: {source[0]} @ {source[1][:12]}",
            f"Changed since last launch: {changed}",
            f"Repository: {repo.name} (id {repo.id}), the dashboard's own launch repo",
            "What happens: the collector stops; its logon task starts it again; running agents keep going (they are "
            "picked up again); the result shows on this run (for example: Restarted: ok, 14 s)",
            f"Logon task: {plan.task} (registered and current)",
            f"Helper: started by its own task, {plan.restart_task}, outside the collector's job (registered with "
            f"autostart, on demand only); it never stops anything itself",
            f"The task runs: {' '.join(shown(a) for a in plan.argv)} (no window)",
            f"Its fixed values, in a request file the helper reads once and deletes (refused when over "
            f"{int(restart_helper.REQUEST_MAX_AGE_S)} s old): this collector's pid {plan.pid} (started "
            f"{restart_helper.filetime_text(plan.created)}), the logon task, port {plan.port}, the result file",
            f"Result file: {shown(plan.result)}",
            f"Request file: {shown(str(hooks.request_path))}",
            f"Runs from: {shown(str(hooks.root))} (the collector's own checkout, not an export at the ref)",
            f"It waits up to {int(restart_helper.EXIT_WAIT_S)} s for this collector to exit and up to "
            f"{int(restart_helper.TASK_WAIT_S)} s for the logon task's old instance to end, starts the logon task once, "
            f"then waits up to {int(restart_helper.HEALTH_WAIT_S)} s for a signed answer from a new collector",
            "Nothing else runs: no commands, no params; no run is stopped (the restart is refused while one would be)",
        ]
        if max(map(len, lines)) > 300:
            raise LaunchError(409, "template refused", "A line is too long to show in the summary.")
        summary = "\n".join(_ascii_line(line, 300) for line in lines)
        if request is not None:  # B8c: the request's section leads (its digest binds it), then the full summary
            summary = "\n".join([*self._request_lines(request, privacy, Path(repo.path)), summary])
        launch_id, script_id = str(uuid.uuid4()), str(uuid.uuid4())
        record = Record(launch_id=launch_id, run_id=schema.make_run_id(schema.AGENT_KIND_SCRIPT, script_id),
                        session_id=script_id, template_id=job.id, template_version=job.version, repo_id=repo.id,
                        repo_path=repo.path, worktree="", branch="", base_commit=source[1], model="",
                        permission_mode="", may_run_commands=True, max_turns=0, wall_s=settings.wall_s, kind="script",
                        restart={"state": "starting"})
        live = self.presence is not None and self.presence.available()
        nonce = self.presence.issue(PURPOSE, launch_id) if live else secrets.token_hex(16)
        if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce):
            raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
        with self._lock:
            self._purge_pending()
            if MAX_PENDING <= len(self._pending):
                raise LaunchError(503, "too many pending", "Too many launches are waiting for Hello. Try again later.")
            self._pending[launch_id] = Pending(launch_id, nonce, summary, self.mono(), record, [], b"", False, "",
                                               job.id, job.version, repos_digest_of(settings),
                                               request_id=request.request_id if request is not None else None,
                                               restart=plan)
            self.counts["prepared"] += 1
        return {"ok": True, "launch_id": launch_id, "nonce": nonce, "summary": summary,
                "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                "expires_in_s": PREPARE_TTL_S, "may_run_commands": True, "presence": live}

    def _restart_start(self, pending: Pending) -> None:
        """(the start thread) Hand the restart over: an old result file goes, the record says "handed" (saved BEFORE the
        helper starts, so the next collector can match its result), C2b: the request file is written (the collector's
        own values and the time), the restart task runs (schtasks /Run: Task Scheduler starts the helper, outside this
        collector's job), then the collector shuts down through its normal path. A failed write or /Run (an exit code
        other than 0, or no run at all) ends the restart as "error", the request file goes, and nothing shuts down."""
        record, plan, hooks = pending.record, pending.restart, self.restart
        unanswered = False
        try:
            if hooks is None:
                raise LaunchError(503, "restart unavailable", RESTART_UNAVAILABLE)
            try:
                os.unlink(hooks.result_path)  # a result left from before is never matched to this restart
            except FileNotFoundError:
                pass
            with self._lock:
                record.restart = {"state": "handed"}
                record.status = "running"
                record.started_fs = self.fs_time()
                self._handed_here = record.launch_id  # fix round M-a: from now on this collector takes no commits
                self._save_state()
            self._emit_built(lambda: [self._launched_event(record), *self._script_start_events(record)])
            restart_helper.write_request(hooks.request_path, restart_helper.request_values(
                plan.pid, plan.created, plan.task, plan.result, plan.port, self.wall()))
            unanswered = True  # (review L3: a /Run that raised, say timed out, may still have started the helper)
            code = hooks.run_task()
            unanswered = False
            if code != 0:  # (schtasks' own failure: the task is missing, disabled or refused)
                raise LaunchError(500, "restart task", "The restart task could not be run.")
            with self._lock:  # review M1: this collector also watches for the result (bounded), in case it never goes
                self._restart_wait[record.launch_id] = self.mono() + RESTART_WAIT_S
                self._last_handoff = self.mono()  # fix round L-b: a helper exists now, whatever ends the record
        except Exception as error:  # noqa: BLE001 - the helper never got it: the collector stays up, the run ends "error"
            unanswered = unanswered and getattr(error, "label", None) == RUN_TIMED_OUT  # (not refused or missing)
            if hooks is not None:
                try:  # C2b: a request nobody will read must not wait for a later run of the task
                    os.unlink(hooks.request_path)
                except OSError:
                    pass
            with self._lock:
                if unanswered:  # (review L3) a helper may have the request: no second one within the wait
                    self._last_handoff = self.mono()
                if record.status != "ended":
                    self._emit_built(lambda: [self._launched_event(record)])
                    self._finish(record, "error", None)
            return
        try:
            hooks.shutdown()
        except Exception:  # noqa: BLE001 - review M1: the collector stays up, so the restart ends now as "error" (the
            with self._lock:  # helper finds this collector still running after 150 s; its result is then dropped)
                self._restart_wait.pop(record.launch_id, None)
                if record.status != "ended":
                    self._finish(record, "error", None)

    def _check_restart(self, at_start: bool = False) -> None:
        """(lock held) At the start, and on each tick while a restart waits (re-adopted, or handed by this collector
        and it never went: review M1): the helper's result file is read
        strictly and deleted (restart_helper.read_result: one word and a bounded number, else "unreadable"). It ends the
        waiting restart (job.result on its run); with none waiting it is dropped quietly. A wait past RESTART_WAIT_S ends
        the restart as lost."""
        hooks = self.restart
        if hooks is None or not (at_start or self._restart_wait):
            return
        try:
            found = hooks.take_result()
        except Exception:  # noqa: BLE001 - (read_result never raises; a fake might)
            found = None
        waiting = [self._records[i] for i in self._restart_wait
                   if i in self._records and self._records[i].status != "ended"]
        if found is not None and waiting:
            word, seconds = found if isinstance(found, tuple) and len(found) == 2 else (restart_helper.UNREADABLE, None)
            if word not in restart_helper.WORDS or not (type(seconds) is int
                                                         and 0 <= seconds <= restart_helper.MAX_SECONDS):
                word, seconds = restart_helper.UNREADABLE, None
            record = max(waiting, key=lambda r: r.started_wall)
            self._restart_wait.pop(record.launch_id, None)
            record.restart = {"state": "done", "word": word, "seconds": seconds}
            self._finish(record, "completed", None)
        now = self.mono()
        for launch_id, deadline in list(self._restart_wait.items()):
            record = self._records.get(launch_id)
            if record is None or record.status == "ended":
                self._restart_wait.pop(launch_id, None)
            elif now >= deadline:
                self._restart_wait.pop(launch_id, None)
                self._finish(record, "lost", None)

    def _script_start(self, pending: Pending) -> None:
        """(the start thread) The fresh worktree at the reviewed snapshot, the slot probed again, the temp folder, the job,
        then the first command. Any failure ends the launch as "error"."""
        record, plan = pending.record, pending.script
        try:
            self._ensure_worktrees(Path(record.worktree).parent)
            done = self.git(Path(record.repo_path), ["-c", "core.hooksPath=", "worktree", "add", "-b", record.branch,
                                                     record.worktree, record.base_commit])
            if done.code != 0:
                raise LaunchError(500, "worktree", refusal_of(done) or "The worktree could not be created.")
            with self._lock:
                held = self._held_slots() - {record.params.get("slot")}
                slot = stage_checks.pick_slot(held, self.port_free, prefer=record.params.get("slot"))
                if slot is None:
                    raise LaunchError(409, "no free slot", "No dev-server slot is free.")
                record.params = {"slot": slot}  # L14: the slot it really got (run.launched carries it)
                if record.stop_by is not None:
                    self._finish(record, "stopped", None)
                    return
            temp = Path(plan.temp)
            temp.mkdir()  # inherits the private launch folder's ACL
            for name in stage_checks.TEMP_DIRS:
                (temp / name).mkdir()
            env = stage_checks.build_env(plan.tools, temp, slot)
            if self._breakaway is None:
                self._breakaway = self.jobs.breakaway()
            job = self.jobs.create(job_name(record.launch_id), named=False)  # b9b B3: never reopened, so anonymous
            try:
                self.jobs.kill_on_close(job)  # a collector crash ends the tree too (it could never be adopted)
            except Exception:
                self.jobs.close(job)
                raise
            with self._lock:
                self._live[record.launch_id] = Live(job, None)
                self._scripts[record.launch_id] = ScriptState(plan, env)
                record.status = "running"
                record.started_fs = self.fs_time()
                self._save_state()
            self._emit_built(lambda: [self._launched_event(record), *self._script_start_events(record)])
            self._script_spawn(record)
        except Exception:  # noqa: BLE001 - any failure before the run is going ends it as "error" (type only)
            with self._lock:
                if record.status != "ended":
                    self._emit_built(lambda: [self._launched_event(record)])
                    self._finish(record, "error", None)
                if record.launch_id not in self._scripts and Path(plan.temp).exists():  # made, never handed to a run
                    shutil.rmtree(plan.temp, ignore_errors=True)
                    if Path(plan.temp).exists():
                        self._undeleted_dirs.add(str(plan.temp))

    def _script_spawn(self, record: Record) -> None:
        """Start the script's next command in its job (stdout to a file in the run's temp folder, stdin closed at once).
        A failed spawn records the command as failed (exit code None) and lets tick move on."""
        with self._lock:
            state = self._scripts.get(record.launch_id)
            live = self._live.get(record.launch_id)
            if state is None or live is None or record.status == "ended":
                return
            index = len(record.commands)
            name, check, argv, cwd, timeout, symbolic = state.plan.commands[index]
            state.index, state.started, state.spawning = index, self.mono(), True
            state.timed_out = state.capped = False
            out_path = Path(state.plan.temp) / f"out-{index}.log"
            state.out = str(out_path)
        try:
            stage_checks.check_resolved(list(argv), state.plan.tools, str(self.worktrees))  # H6: again, at the spawn
            with open(out_path, "xb") as out:
                spawned = self.jobs.spawn(list(argv), cwd=str(Path(record.worktree) / cwd), env=dict(state.env),
                                          stdout=out, job=live.job, flags=self._breakaway.flag)
        except Exception:  # noqa: BLE001 - recorded as a command that did not run
            with self._lock:
                state.process, state.spawn_failed, state.spawning = None, True, False
            return
        stdin = getattr(spawned.process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()  # nothing is ever written to a command
            except OSError:
                pass
        with self._lock:
            state.process, state.spawn_failed, state.spawning = spawned.process, False, False
            live.process = spawned.process
            record.pid, record.created = spawned.pid, spawned.created
            if record.stop_by is not None:  # a Stop that came while it was being spawned
                self.jobs.terminate(live.job)

    def _tick_scripts(self) -> None:
        """Every tick: each running script's limits, and the end of its current command (read outside the lock)."""
        done = []
        with self._lock:
            now, wall = self.mono(), self.wall()
            for record in list(self._records.values()):
                if record.kind != "script" or record.status not in ("running", "stopping") \
                        or record.launch_id in self._ending:
                    continue
                state, live = self._scripts.get(record.launch_id), self._live.get(record.launch_id)
                if state is None or live is None or state.index is None or state.spawning:
                    if state is not None and record.stop_by is None and self._over_wall(record, now, wall):
                        self._request_stop(record, "limit")
                    continue
                if record.stop_by is None and self._over_wall(record, now, wall):
                    self._request_stop(record, "limit")
                process = state.process
                running = process is not None and process.poll() is None
                if running and not state.timed_out and now - state.started >= state.plan.commands[state.index][4]:
                    state.timed_out = True  # its own timeout: the job's tree ends (the next command still runs)
                    self.jobs.terminate(live.job)
                if running and not state.capped and _size(state.out) > stage_checks.MAX_OUTPUT_BYTES:
                    state.capped = True
                    self.jobs.terminate(live.job)
                if running:
                    continue
                self._ending.add(record.launch_id)
                done.append((record, state, live, None if process is None else process.poll()))
        for record, state, live, code in done:
            result = self._command_result(record, state, code)
            with self._lock:
                self._ending.discard(record.launch_id)
                if record.status == "ended":
                    continue
                if result is not None:
                    if "job_summary" in result and record.job is not None and record.stop_by is None:  # C1a: a stopped
                        # run's summary is never applied (its file is still read once and deleted)
                        read, summary = result.pop("job_summary")
                        record.job = {**record.job, "summary": summary, "summary_state": read}
                    result.pop("job_summary", None)
                    record.commands.append(result)
                    self._save_quietly()
                more = len(record.commands) < len(state.plan.commands)
                setup_failed = result is not None and result["check"] is False and result.get("exit_code") != 0
                if record.stop_by is not None or not more or setup_failed:
                    reason = {"user": "stopped", "limit": "limit"}.get(record.stop_by, "completed")
                    self.jobs.terminate(live.job)
                    self._finish(record, reason, None, terminated=True)
                    continue
                self.jobs.terminate(live.job)  # what the command left running (a server pytest started) ends before the next
            self._script_spawn(record)

    def _over_wall(self, record: Record, now: float, wall: float) -> bool:
        started = self._started_mono.get(record.launch_id)
        return (now - started if started is not None else wall - record.started_wall) >= record.wall_s

    def _command_result(self, record: Record, state: "ScriptState", code) -> dict | None:
        """One finished command's facts: its exit code, whether it timed out, and the counts from its output tail (read,
        then the file is deleted). Never a byte of the output itself."""
        if state.out is None or state.index is None or state.index != len(record.commands):
            return None
        name, check, argv, cwd, timeout, symbolic = state.plan.commands[state.index]
        out = Path(state.out)
        tail = stage_checks.read_tail(out) if check in stage_checks.CHECK_KINDS else b""  # (exit, json_summary: none)
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass  # the temp folder goes at the end
        state.out = None
        counts = stage_checks.parse_counts(check, tail) if check else {}
        del tail
        failed_to_start = state.process is None
        result = {"index": state.index, "name": name, "check": check is not None, "check_kind": check,
                  "argv": list(symbolic), "exit_code": None if failed_to_start or code is None else int(code),
                  "timed_out": state.timed_out, "output_capped": state.capped, "skipped": False,
                  "duration_ms": int(max(0.0, self.mono() - state.started) * 1000), "counts": counts}
        job = state.plan.job
        if job is not None and check == "json_summary":  # C1a: the allowlist read, then the file deleted (always)
            path = job.out_files[state.index]
            result["job_summary"] = saved_jobs.read_summary(Path(path), job.job_id) if path else ("missing", None)
        return result

    def _script_finish(self, record: Record, reason: str) -> None:
        """(lock held, from _finish) The commands that never ran are recorded as skipped; the verdict is every check's exit
        0; the driver state and the temp folder go."""
        if record.restart is not None:  # C2: no commands, no checks: a completed restart's outcome is the helper's word
            if record.restart.get("state") != "done":
                record.restart = {"state": "ended"}
            record.checks_passed = None
            if reason == "completed":
                record.outcome = "success" if record.restart.get("word") == "ok" else "fail"
            return
        state = self._scripts.pop(record.launch_id, None)
        if state is not None:
            for index in range(len(record.commands), len(state.plan.commands)):
                name, check, _argv, _cwd, _timeout, symbolic = state.plan.commands[index]
                record.commands.append({"index": index, "name": name, "check": check is not None, "check_kind": check,
                                        "argv": list(symbolic), "exit_code": None, "timed_out": False,
                                        "output_capped": False, "skipped": True, "duration_ms": 0, "counts": {}})
            saved_jobs.remove_tree(state.plan.temp)
            if os.path.lexists(state.plan.temp):
                self._undeleted_dirs.add(state.plan.temp)
        checks = [c for c in record.commands if c.get("check")]
        record.checks_passed = bool(checks) and reason == "completed" and all(
            c.get("exit_code") == 0 and not c.get("timed_out") and not c.get("skipped") for c in checks)
        if reason == "completed":  # (stopped, limit, lost and error keep outcome_of's)
            record.outcome = "success" if record.checks_passed else "fail"

    def _script_start_events(self, r: Record) -> list[dict]:
        ts = r.started_ts or now_ts(self.wall())
        return [self._event("run.started", r.run_id, f"launch:{r.launch_id}:run.started",
                            {"session_id": r.session_id, "script_name": r.template_id,  # C1a: a job's own id
                             "project_label": self._repo_project(r)},
                            ts, kind=schema.AGENT_KIND_SCRIPT),
                self._event("run.status", r.run_id, f"launch:{r.launch_id}:working", {"status": "working"}, ts,
                            kind=schema.AGENT_KIND_SCRIPT)]

    def _script_end_events(self, r: Record, ts: str) -> list[dict]:
        """A script's end: each command's facts (checks.command), one dashboard score (eval.score, source "dashboard":
        the collector ran it; counts from the run's own output) and the board's run.ended."""
        kind = schema.AGENT_KIND_SCRIPT
        events = []
        if r.restart is not None:  # C2: the helper's result (when it was read) and the board's run.ended; no score
            if r.restart.get("state") == "done":
                events.append(self._event("job.result", r.run_id, f"launch:{r.launch_id}:result", {
                    "launch_id": r.launch_id, "word": r.restart.get("word"), "seconds": r.restart.get("seconds")},
                    ts, kind=kind))
            return [*events, self._run_ended_event(r, ts)]
        for c in r.commands:
            events.append(self._event("checks.command", r.run_id, f"launch:{r.launch_id}:command:{c['index']}", {
                "launch_id": r.launch_id, "index": c["index"], "name": c["name"], "check": c["check"],
                "argv": c["argv"], "exit_code": c.get("exit_code"), "timed_out": c.get("timed_out"),
                "skipped": c.get("skipped"), "duration_ms": c.get("duration_ms"), "counts": c.get("counts") or None,
                "parsed_from": "run_output" if c.get("counts") else None}, ts, kind=kind))
        metrics: dict = {}
        checks: dict = {}
        for c in r.commands:
            metrics.update(c.get("counts") or {})
            if c.get("check_kind"):  # (C1a: a job's checks by command name: two `exit` checks are two checks)
                key = c["name"].replace("-", "_") if r.job else c["check_kind"]
                checks[key] = c.get("exit_code") == 0 and not c.get("timed_out") and not c.get("skipped")
        metrics["checks_passed"] = sum(checks.values())
        metrics["checks_total"] = len(checks)
        summary = (r.job or {}).get("summary") or {}  # C1a: a job's summary numbers (never its booleans or labels)
        metrics.update({k: v for k, v in summary.items() if type(v) in (int, float)})
        events.append(self._event("eval.score", r.run_id, f"launch:{r.launch_id}:score", {
            "source": "dashboard", "dataset_id": r.template_id, "metrics": metrics, "checks": checks,
            "primary": "checks_passed", "direction": "higher", "launch_id": r.launch_id,
            "parsed_from": "run_output"}, ts, kind=kind))
        duration = int(max(0.0, _ts_epoch(r.ended_ts, r.started_wall) - r.started_wall) * 1000) if r.started_wall \
            else None
        events.append(self._event("run.ended", r.run_id, f"launch:{r.launch_id}:run.ended", {
            "outcome": r.outcome, "duration_ms": duration, "exit_reason": "finished"}, ts, kind=kind))
        return events

    def _run_ended_event(self, r: Record, ts: str) -> dict:
        """C2: the restart run's run.ended for the board (as a script's: its outcome, how long it was up)."""
        took = None
        if r.started_wall:
            took = int(1000 * max(0.0, _ts_epoch(r.ended_ts, r.started_wall) - r.started_wall))
        return self._event("run.ended", r.run_id, f"launch:{r.launch_id}:run.ended",
                           {"outcome": r.outcome, "duration_ms": took, "exit_reason": "finished"}, ts,
                           kind=schema.AGENT_KIND_SCRIPT)

    # --- B8c: launch requests (docs/briefs/s4-b8c-requests.md; its "Draft 2: binding changes" win) ------------------------
    # An agent ASKS for a launch on the collector's ingest channel (the ingest token: any same-user agent has it, so who
    # sent it is never trusted). A request holds only typed values the launch dialog could have picked, validated against
    # the options at ingest, and pins what it was validated against (the launch repo's HEAD, the template's version).
    # Approval is the normal prepare and commit with Hello, built from the STORED fields only; commit consumes the request
    # under the launcher lock together with the record. The launcher is the one owner (memory and the state file); the
    # store gets launch.requested / launch.request_ended for history only.
    def _requests_on(self, settings: LaunchSettings, approved: bool | None = None) -> bool:
        """On only when the settings file AND its Hello-approved doc say so, and that approval holds (Draft 2 H2)."""
        if not settings.requests or settings.approved is None or settings.approved.doc.get("requests") is not True:
            return False
        return self.settings_approved(settings) if approved is None else approved

    def request_launch(self, body) -> tuple[int, dict]:
        """POST /ingest/launch-request: {request_id, state} or one fixed error string. Nothing from the body is echoed."""
        try:
            return 200, self._request_launch(body)
        except RequestRefused as refused:
            with self._lock:  # (second review nit: counts change under the lock)
                self.counts["requests_refused"] = self.counts.get("requests_refused", 0) + 1
            return refused.status, {"error": refused.error}

    def _request_launch(self, body) -> dict:
        if not isinstance(body, dict) or "repo" not in body or set(body) - REQUEST_KEYS \
                or ("template" in body) == ("job" in body) or ("params" in body and "job" not in body):
            raise RequestRefused("bad request")  # (C1a: a template or a job, never both; params only for a job)
        for key in REQUEST_KEYS - {"slot", "params"}:
            value = body.get(key)
            if value is not None and (not isinstance(value, str) or not 0 < len(value) <= REQUEST_MAX_STR):
                raise RequestRefused("bad request")
        params = body.get("params")
        if params is not None and not (isinstance(params, dict) and len(params) <= saved_jobs.MAX_PARAMS and all(
                isinstance(k, str) and isinstance(v, str) and 0 < len(k) <= 32 and 0 < len(v) <= 40
                for k, v in params.items())):
            raise RequestRefused("bad request")
        slot = body.get("slot")
        if slot is not None and type(slot) is not int:
            raise RequestRefused("bad request")
        claimed = body.get("claimed_session")
        if claimed is not None and not UUID_RX.fullmatch(claimed):
            raise RequestRefused("bad request")
        settings = self.settings()
        if not settings.requests:
            raise RequestRefused("requests off")
        if not self.settings_approved(settings):
            raise RequestRefused("settings unapproved")
        if not self._requests_on(settings, approved=True):
            raise RequestRefused("requests off")  # the file says on, the approval doesn't: never on
        repo = request_repo(settings, body["repo"])
        if repo is None:
            raise RequestRefused("not an option")
        with self._lock:  # cheap first: a full book refuses before any git runs (a flood costs no git)
            self._expire_requests()
            if len(self._requests) >= MAX_OPEN_REQUESTS and not any(a.matches(body, repo.id)
                                                                     for a in self._requests.values()):
                raise RequestRefused("too many requests")
        ask = self._validated_ask(body, settings, repo, claimed)
        with self._lock:
            self._expire_requests()
            same = next((a for a in self._requests.values() if a.key == ask.key), None)
            if same is not None:  # an identical request while one is open: a no-op. It names the open one only to the
                # session that opened it (planner addition: a request id is a capability, never handed to another asker)
                if ask.claimed_session is not None and ask.claimed_session == same.claimed_session:
                    return {"ok": True, "request_id": same.request_id, "state": "open"}
                return {"ok": True, "state": "open"}
            if len(self._requests) >= MAX_OPEN_REQUESTS:
                raise RequestRefused("too many requests")
            if not self._requests_on(self.settings()):  # second review L1: turned off while this one was validated
                raise RequestRefused("requests off")
            self._requests[ask.request_id] = ask
            try:
                self._save_state()
            except Exception:  # noqa: BLE001 - never an open request the state file doesn't hold
                self._requests.pop(ask.request_id, None)
                raise RequestRefused("busy") from None
            self.counts["requests"] = self.counts.get("requests", 0) + 1
            self._emit_built(lambda: [self._event("launch.requested", request_run_id(ask.request_id),
                                                  f"request:{ask.request_id}", ask.event_data(), ask.created_ts)])
        return {"ok": True, "request_id": ask.request_id, "state": "open"}

    def _validated_ask(self, body: dict, settings: LaunchSettings, repo: Repo, claimed: str | None) -> "LaunchAsk":
        """Every field as the launch dialog would offer it, at the approved template ref and the launch repo's HEAD (the
        template from the dashboard's ref, the brief list from the launch repo: two different refs, kept apart)."""
        refused = RequestRefused("not an option")
        if "job" in body:  # C1a
            return self._validated_job_ask(body, settings, repo, claimed)
        try:
            if body.get("template") == LOOP_PROPOSER:  # C5b: never through a launch request either
                raise refused
            source = template_source(self.git, self.dashboard, settings.template_ref, None)
            template = load_template(self.git, self.dashboard, body["template"], source[1])
            base = resolve_commit(self.git, Path(repo.path), "HEAD")
        except LaunchError:
            raise refused from None
        step = template.id if template.id in PIPELINE_STEPS else None
        parent = body.get("parent_launch")
        if step in REQUEST_PARENT_STEPS:  # a later pipeline step: it follows a launch, and carries that line's params
            if parent is None or body.get("brief") is not None or body.get("slot") is not None:
                raise refused
            parent = self._request_parent(parent, repo, step)
        elif parent is not None:
            raise refused
        if getattr(template, "kind", "agent") == "script":  # B8b: no model ("" in the request book)
            if body.get("model") is not None:
                raise refused
            model = ""
        else:
            model = body.get("model") or template.models[0]
            if model not in template.models:
                raise refused
        needs = template.params if parent is None else set()
        brief, slot = body.get("brief"), body.get("slot")
        if ("brief_path" in needs) != (brief is not None) or ("slot" in needs) != (slot is not None):
            raise refused
        if brief is not None and not (len(brief) <= MAX_BRIEF_CHARS and BRIEF_RX.fullmatch(brief)
                                      and "/../" not in f"/{brief}/"  # (brief_blob_ok also finds a missing one)
                                      and brief_blob_ok(self.git, Path(repo.path), base, brief)):  # (second review L2)
            raise refused
        if slot is not None and not _int_in(slot, 1, 9):
            raise refused
        wall = self.wall()
        return LaunchAsk(str(uuid.uuid4()), template.id, repo.id, brief, slot, model, parent, claimed, wall,
                         now_ts(wall), base, template.version)

    def _validated_job_ask(self, body: dict, settings: LaunchSettings, repo: Repo, claimed: str | None) -> "LaunchAsk":
        """C1a (plan 3.6): a job id and typed params only, validated like the launch dialog would (the dashboard's own
        launch repo, the job at the approved template ref, each param's type and range). An app_port is never asked for
        here: it is filled when the user opens the request in the app (that prepare is the app's own signed request)."""
        refused = RequestRefused("not an option")
        if any(body.get(k) is not None for k in ("brief", "slot", "model", "parent_launch")):
            raise refused
        dashboard = self._is_dashboard(repo.id, repo.path)
        if not dashboard:
            raise refused
        try:
            source = template_source(self.git, self.dashboard, settings.template_ref, None)
            job = load_job(self.git, self.dashboard, body["job"], source[1])
            given = saved_jobs.params_from_text(job, body.get("params") or {})
            given = saved_jobs.validate_params(job, given, lambda: saved_jobs.commit_choices(self.git, Path(repo.path)))
            # (fix round L3: the defaults filled in, so `--job soak` and `--param minutes=60` are the same request)
            base = resolve_commit(self.git, Path(repo.path), "HEAD")
        except (LaunchError, saved_jobs.JobError):
            raise refused from None
        wall = self.wall()
        return LaunchAsk(str(uuid.uuid4()), job.id, repo.id, None, None, "", None, claimed, wall, now_ts(wall), base,
                         job.version, job_params=given)

    def _request_parent(self, given: str, repo: Repo, step: str) -> str:
        """Draft 2 H3: a known pipeline launch in that repo (the full id, or its unique 8-hex short id) whose step can come
        right before `step`. Nothing more here: whether it ended, its snapshot, verdict and the cap are prepare's (_link)."""
        full = UUID_RX.fullmatch(given) is not None
        if not full and not SHORT_ID_RX.fullmatch(given):
            raise RequestRefused("not an option")
        with self._lock:
            found = [r for r in self._records.values() if r.pipeline_id is not None and r.repo_id == repo.id
                     and (r.launch_id == given if full else short_id(r.launch_id) == given)]
        if len(found) != 1 or found[0].step not in REQUEST_PARENT_STEPS[step]:
            raise RequestRefused("not an option")  # unknown, ambiguous, or not a step that can come before this one
        return found[0].launch_id

    def _expire_requests(self) -> bool:
        """(lock held) End every request past REQUEST_TTL_S as `expired`. True when one ended."""
        now = self.wall()
        old = [a for a in self._requests.values() if now - a.created_wall >= REQUEST_TTL_S]
        for ask in old:
            self._end_request(ask, "expired")
        return bool(old)

    def _end_request(self, ask: "LaunchAsk", reason: str, launch_id: str | None = None) -> None:
        """(lock held) The request leaves the book; its end goes to the store as history. The caller saves the state."""
        self._requests.pop(ask.request_id, None)
        self.counts["requests_ended"] = self.counts.get("requests_ended", 0) + 1
        data = {"request_id": ask.request_id, "reason": reason, "launch_id": launch_id}
        self._emit_built(lambda: [self._event("launch.request_ended", request_run_id(ask.request_id),
                                              f"request:{ask.request_id}:ended", data, now_ts(self.wall()))])

    def _save_quietly(self) -> None:
        try:
            self._save_state()
        except (OSError, winsec.NotPrivate, winsec.SecurityError):
            pass

    def end_all_requests(self, reason: str) -> int:
        with self._lock:
            asks = list(self._requests.values())
            for ask in asks:
                self._end_request(ask, reason)
            if asks:
                self._save_quietly()
        return len(asks)

    def _tick_requests(self) -> None:
        """(lock held, every tick) Expiry, and Draft 2 H13: a settings file that says requests are off ends them all."""
        if not self._requests:
            return
        changed = self._expire_requests()
        if self._requests and not requests_allowed_by_file(self.settings()):  # (second review L4: or not approved)
            for ask in list(self._requests.values()):
                self._end_request(ask, "requests_off")
            changed = True
        if changed:
            self._save_quietly()

    def dismiss_requests(self, body) -> tuple[int, dict]:
        """POST /launch/requests/dismiss {request_id} or {all: true}. No Hello: it only takes something away."""
        if isinstance(body, dict) and set(body) == {"all"} and body["all"] is True:  # (not == {"all": True}: 1 == True)
            ids = None
        elif isinstance(body, dict) and set(body) == {"request_id"} and isinstance(body["request_id"], str) \
                and UUID_RX.fullmatch(body["request_id"]):
            ids = [body["request_id"]]
        else:
            return 400, {"error": "invalid request", "message": "The dismissal was not understood."}
        with self._lock:
            asks = list(self._requests.values()) if ids is None else [a for a in self._requests.values()
                                                                       if a.request_id in ids]
            if ids is not None and not asks:
                return 409, {"error": "unknown request", "message": "That request is not open."}
            for ask in asks:
                self._end_request(ask, "dismissed")
            self._save_quietly()
        return 200, {"ok": True, "dismissed": len(asks)}

    def _prepare_request(self, body: dict, app_port=None) -> dict:
        """Draft 2 H6: a prepare for a request takes exactly {request_id, privacy}; the launch is built from the request's
        STORED fields, pinned to the HEAD and the template version it was validated against, and re-validated by the
        normal prepare. A permanent refusal ends the request (refused_at_approval); a transient one leaves it open (H4)."""
        if set(body) - REQUEST_PREPARE_KEYS or not isinstance(body["request_id"], str) \
                or not UUID_RX.fullmatch(body["request_id"]):
            raise LaunchError(400, "invalid request", "A request's launch takes only its request id and privacy.")
        privacy = body.get("privacy", "full")
        if privacy not in PRIVACY_LEVELS:
            raise LaunchError(400, "invalid request", "privacy is off, semi or full.")
        with self._lock:
            if self._expire_requests():
                self._save_quietly()
            ask = self._requests.get(body["request_id"])
        if ask is None:
            raise LaunchError(409, "request closed", "That request is no longer open (approved, dismissed or expired).")
        settings = self.settings()
        if not self._requests_on(settings):
            raise LaunchError(409, "requests off", "Launch requests are off, or their setting is not approved.")
        built = {"template_id": ask.template_id, "repo": ask.repo_id, "model": ask.model, "params": ask.params(),
                 "template_version": ask.template_version, "privacy": privacy}
        if ask.template_id == CHECKS:  # B8b: a script runs no model
            del built["model"]
        try:
            if ask.job_params is not None:  # C1a: a job (its own HEAD pin is moot: no brief; the job's version is pinned)
                return self._prepare({"job_id": ask.template_id, "repo": ask.repo_id, "params": dict(ask.job_params),
                                      "privacy": privacy, "template_version": ask.template_version},
                                     request=ask, app_port=app_port)
            if ask.parent_launch is not None:
                with self._lock:
                    known = ask.parent_launch in self._records
                if not known:  # b9b fix round: a wipe cleared the launch it follows (a permanent refusal: ends it)
                    raise LaunchError(409, "unknown parent", "The launch this request follows is no longer known "
                                                             "(cleared by a wipe or pruned): ask again.")
                built["parent_launch"] = ask.parent_launch
            else:
                built["base"] = ask.base_commit
                repo = settings.repo(ask.repo_id)
                if repo is None:
                    raise LaunchError(400, "unknown repo",
                                      "That launch repository is not listed in Settings -> Launch & approvals.")
                if resolve_commit(self.git, Path(repo.path), "HEAD") != ask.base_commit:  # Draft 2 H1: pinned
                    raise LaunchError(409, "version mismatch", "The launch repo's HEAD moved since the request (a brief "
                                                               "may have changed): dismiss it and ask again.")
                if ask.brief is not None and not brief_blob_ok(self.git, Path(repo.path), ask.base_commit, ask.brief):
                    raise LaunchError(400, "invalid brief", "The brief is not a plain file at the request's commit, "
                                                            "or another path differs from it only in case.")
            return self._prepare(built, request=ask)
        except LaunchError as error:
            if error.error in PERMANENT_REFUSALS:
                with self._lock:
                    if self._requests.get(ask.request_id) is ask:
                        self._end_request(ask, "refused_at_approval")
                        self._save_quietly()
            raise

    def _request_lines(self, ask: "LaunchAsk", privacy: str, repo_path: Path) -> list[str]:
        """The summary's "Requested by an agent" section (inside the signed text). Draft 2 H8: only the CLAIMED session's
        uuid; the UI looks up a title under the board's privacy rules and shows it outside the summary, as a claim."""
        lines = [f"Requested by an agent: made {ask.created_ts}; the brief may have been written by an agent",
                 f"Request: {ask.request_id}",
                 f"Claimed session: {ask.claimed_session or 'none given'}"]
        if ask.brief is None:
            return lines
        spec = f"{ask.base_commit}:{ask.brief}"
        done = self.git(repo_path, ["rev-parse", "--verify", "--quiet", "--end-of-options", spec])
        blob = done.out.decode("ascii", "replace").strip()
        blob = blob[:12] if done.code == 0 and COMMIT_RX.fullmatch(blob) else "unknown"
        done = self.git(repo_path, ["log", "-1", "--format=%H %cI", "--end-of-options", ask.base_commit, "--", ask.brief])
        words = done.out.decode("ascii", "replace").strip().split(" ") if done.code == 0 else []
        changed = f"{words[0][:12]} at {_ascii_line(words[1], 40)}" if len(words) == 2 and COMMIT_RX.fullmatch(words[0]) \
            else "unknown"
        lines.append(f"Brief blob: {blob}; last changed in {changed}")
        if privacy == "off":  # the brief's first lines (like prompt_preview), so what an agent wrote is read before Hello
            done = self.git(repo_path, ["cat-file", "blob", spec])
            text = done.out.decode("utf-8", "replace") if done.code == 0 else ""
            first = [line for line in text.splitlines() if line.strip()][:BRIEF_PREVIEW_LINES]
            lines.append("Brief (first lines):")
            lines.extend(f"  | {_ascii_line(line)}" for line in first)
        return lines

    def _take_request(self, request_id: str | None, on: bool) -> "LaunchAsk | None":
        """(lock held, at commit) Draft 2 H6: the request is still open, unexpired and requests are still on; it is taken
        out here, together with the record's insert (the caller puts it back if the state can't be saved)."""
        if request_id is None:
            return None
        self._expire_requests()
        ask = self._requests.get(request_id)
        if ask is None or not on:
            raise LaunchError(409, "request closed", "That request was dismissed, expired or turned off before the "
                                                     "approval; nothing was started.")
        self._requests.pop(request_id)
        return ask

    def _requests_view(self, now: float) -> list[dict]:
        return [{"request_id": a.request_id, "template_id": a.template_id, "repo": a.repo_id, "brief": a.brief,
                 "slot": a.slot, "model": a.model, "parent_launch": a.parent_launch,
                 "claimed_session": a.claimed_session, "created_at": a.created_ts,
                 "job": a.job_params is not None,  # C1a: a job request (template_id is the job id) and its params
                 "params": dict(a.job_params) if a.job_params is not None else None,
                 "age_s": round(max(0.0, now - a.created_wall), 1),
                 "expires_in_s": round(max(0.0, a.created_wall + REQUEST_TTL_S - now), 1)}
                for a in sorted(self._requests.values(), key=lambda a: a.created_wall)
                if now - a.created_wall < REQUEST_TTL_S]  # reads treat anything past 24 h as expired too


@dataclass(frozen=True)
class Link:
    """B8a M3: a launch's place in a pipeline, derived by the launcher."""
    pipeline_id: str | None
    step: str
    fix_round: int
    parent: Record | None  # the launch it follows
    implementer: Record | None  # the pipeline's implementer (its worktree, its params)
    resume: Record | None  # the launch whose session this one continues (B7's Resume, or a fix round)


# --- B8b: script launches (module level: the shapes; the Launcher's B8b block holds the flow) ---------------------------------
CHECKS_DIR_PREFIX = "checks-"  # <launch folder>/checks-<launch id>/: a script run's temp home and output tails
JOB_DIR_PREFIX = saved_jobs.JOB_DIR_PREFIX  # C1a: <launch folder>/job-<launch id>/ (code/, the temp home, out/)


@dataclass(frozen=True)
class ScriptPlan:
    """A prepared script launch: each command as (name, check, resolved argv, cwd, timeout_s, symbolic argv), the toolchain
    it was resolved with and the run's temp folder. Memory only (never in the state file)."""
    commands: tuple
    tools: "stage_checks.Toolchain"
    temp: str
    job: "JobPlan | None" = None  # C1a: a saved job's extra plan (where its code comes from, its env, its summary files)


@dataclass(frozen=True)
class JobPlan:
    """C1a: what a job's start needs beyond a script's. `commit` is what runs: the template commit (exported with git
    archive into <temp>/code) or, with `worktree`, the picked commit (a fresh worktree). `out_files[i]` is command i's
    {out_file} (None when it has none). Memory only, like ScriptPlan."""
    job_id: str
    env: str
    commit: str
    worktree: bool
    out_files: tuple
    app_ports: tuple = ()  # C1a fix round L4: the app_port values Hello showed, looked up again at commit


@dataclass
class ScriptState:
    """A running script's driver state (memory only: a script never survives the collector, it ends as lost)."""
    plan: ScriptPlan
    env: dict
    index: int | None = None
    started: float = 0.0
    out: str | None = None
    process: object | None = None
    timed_out: bool = False
    capped: bool = False
    spawn_failed: bool = False
    spawning: bool = False  # between choosing the command and the process being known (tick leaves it alone)


# --- C2: the collector restart (module level: the shapes and sentences; the Launcher's C2 block holds the flow) -------------
KILL_ON_CLOSE_KINDS = ("script",)  # records whose runs end with the collector (scripts, jobs, loop evals)
RESTART_UNDER_WAY = "A restart is already under way: wait for its result."
RESTARTING = "The collector is restarting: try again in a minute."
AUTOSTART_OFF = "Turn on 'Start the collector at logon' first, or restart it from a Terminal tab."
RESTART_UNAVAILABLE = "Restarting the collector from the app isn't available here: restart it from a Terminal tab."
RESTART_CHANGED = "The collector or its logon task changed since the summary was shown: prepare the restart again."
RESTART_NOT_STOPPABLE = "A restart can't be stopped: the helper has it, and the result shows on this run."
OWN_SETUP = ("This collector was started with its own port, store or secret folder; restart it from a Terminal "
             "tab.")
RUN_TIMED_OUT = "timeout"  # C2b review L3: autostart.TIMED_OUT, a /Run of the restart task that got no answer in time
RESTART_TASK_STALE = ("Autostart's restart task is missing or out of date: turn autostart off and on (or Repair it) in "
                      "Settings, then restart.")  # C2b


def restart_blocked_text(n: int) -> str:
    """Plan 3.4 / review M3: how many runs a restart would stop."""
    if n == 1:
        return "1 run would be stopped by a restart: wait for it to finish."
    return f"{n} runs would be stopped by a restart: wait for them to finish."


def restart_nested_text(n: int) -> str:
    """C2b: how many agent runs and loop proposers were started inside this collector's job (which allows no breakaway:
    the logon task's, usually), so they would keep it alive after the collector exits and no new collector could start.
    (Fix round L3: "the collector's job", not "the logon task": a collector started another way can be in one too.)"""
    if n == 1:
        return ("1 agent run or loop proposer shares this collector's job, so a restart now could leave the collector "
                "down: wait for it to finish.")
    return (f"{n} agent runs or loop proposers share this collector's job, so a restart now could leave the collector "
            f"down: wait for them to finish.")


@dataclass(frozen=True)
class RestartPlan:
    """C2: the values the helper gets, as Hello showed them (C2b: through the request file; argv is the restart task's
    own command line). Memory only."""
    argv: tuple
    task: str
    pid: int
    created: int
    restart_task: str = ""  # C2b
    result: str = ""
    port: int = 0


def _kind_of(r: Record) -> str:
    return schema.AGENT_KIND_SCRIPT if r.kind == "script" else AGENT_KIND


def _script_overrides(r: Record) -> dict:
    """run.launched of a script: no model, mode, turns or CLI; its kind says so (B8b)."""
    if r.kind != "script":
        return {}
    job = {"job": {"env": r.job["env"], "where": r.job["where"], "params": dict(r.job["params"])}} if r.job else {}
    return {"model": None, "permission_mode": None, "max_turns": None, "cli_version": None, "kind": "script", **job}


def _job_end_fields(r: Record) -> dict:
    """launch.ended of a job (C1a): the summary's allowlisted numbers, booleans and labels, and how its file read."""
    if not r.job:
        return {}
    return {"job_summary": dict(r.job["summary"]) if r.job.get("summary") else None,
            "job_summary_state": r.job.get("summary_state")}


def _size(path: str | None) -> int:
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def real_toolchain(*, need_store: bool = True, need_browsers: bool = True):
    """The collector's toolchain: the dashboard's main-checkout venv python and node, git and pnpm found on the collector's
    PATH (outside any worktree), the pnpm store and the Playwright browsers in its own LOCALAPPDATA (C2b: each only when
    needed; the stage-end checks need both). Refused under tests."""
    if _under_test():
        raise RealLaunchRefused("the real toolchain is not available in tests")
    return stage_checks.find_toolchain(dashboard_root(), os.environ, default_worktrees_root(), need_store=need_store,
                                       need_browsers=need_browsers)


def log_warning(text: str) -> None:
    import logging
    logging.getLogger("core.agents.launcher").warning(text)


def _change_words(change: Mapping) -> str:
    (key, _value), = change.items()
    return {"template_ref": "the template ref", "repo_add": "add a launch repo", "repo_rename": "rename a launch repo",
            "repo_remove": "remove a launch repo", "limits": "change the limits",  # A1: both need Hello now
            "approve": "approve the current settings",
            "requests": "allow launch requests",  # B8c
            "loop_wall_s": "change the loop time limit"}.get(key, key)  # C5b


def settings_summary(old: LaunchSettings, new: LaunchSettings, change: Mapping, privacy: str, sha: str,
                     approved: Mapping | None = None) -> str:
    """B8a H2: what the user approves with Hello for a settings change, old -> new (printable ASCII lines; paths only at
    privacy off). The signature covers the new approved doc's sha256, shown last. Review H1: against the last approved
    doc too, so a repo added or repointed by hand in the file is shown with its path at every privacy level."""
    def ref(value):
        return template_ref_name(value)

    def repo_line(r: Repo) -> str:
        return f"{r.name} (id {r.id})" + (f" at {_ascii_line(r.path, 260)}" if privacy == "off" else "")

    lines = ["Launch settings change (needs Windows Hello)", f"Change: {_change_words(change)}"]
    (key, value), = change.items()
    if key in ("template_ref", "approve") or ref(old.template_ref) != ref(new.template_ref):
        lines.append(f"Template ref: {ref(old.template_ref)} -> {ref(new.template_ref)}")
    old_ids = {r.id for r in old.repos}
    for r in new.repos:
        before = old.repo(r.id)
        if r.id not in old_ids:
            lines.append("Repo added: " + repo_line(r))
        elif before is not None and before.name != r.name:
            lines.append(f"Repo renamed: {before.name} -> {r.name} (id {r.id})")
    new_ids = {r.id for r in new.repos}
    lines.extend("Repo removed: " + repo_line(r) for r in old.repos if r.id not in new_ids)  # A1
    if key == "requests" or old.requests != new.requests or (approved is not None and new.requests
                                                              and approved.get("requests") is not True):  # B8c
        # review R2: "before" is what was APPROVED, not the file (a hand edit may have set the file on)
        before = old.requests and (approved is None or approved.get("requests") is True)
        lines.append(f"Launch requests: {'on' if before else 'off'} -> {'on' if new.requests else 'off'} "
                     "(an agent may ask for a launch; each one still needs your Windows Hello)")
    lines.append(f"Limits: runs at once {old.max_runs} -> {new.max_runs}; minutes per run {old.wall_s // 60} -> "
                 f"{new.wall_s // 60}; cost alert ${old.cost_per_hour:.2f}/h -> ${new.cost_per_hour:.2f}/h")
    if key == "loop_wall_s" or old.loop_wall_s != new.loop_wall_s:  # C5b
        lines.append(f"Loop time limit: {old.loop_wall_s / 3600:g} h -> {new.loop_wall_s / 3600:g} h (each improvement "
                     "loop stops at it)")
    if approved is not None:
        if ref(new.template_ref) != approved.get("template_ref"):
            lines.append(f"Template ref last approved: {_ascii_line(str(approved.get('template_ref')), 120)}")
        # A1 review R1: a limit raised by hand above the last approval is shown, so a removal or a tightening never
        # signs it unnoticed (the same as the ref and the repos below)
        was = {k: approved.get(k) for k in ("max_runs", "wall_s", "cost_per_hour")}
        if any(not _num_in(was[k], 0, float("inf")) or min(getattr(old, k), getattr(new, k)) > was[k] for k in was):
            def shown(value, fmt):
                return fmt(value) if _num_in(value, 0, float("inf")) else _ascii_line(str(value), 40)
            lines.append(f"Limits last approved: runs at once {shown(was['max_runs'], str)}; minutes per run "
                         f"{shown(was['wall_s'], lambda v: str(int(v) // 60))}; cost alert "
                         f"{shown(was['cost_per_hour'], lambda v: f'${float(v):.2f}/h')}")
        known = {tuple(r) for r in approved.get("repos", []) if isinstance(r, list)}
        lines.extend(f"Not approved before: {r.name} (id {r.id}) at {_ascii_line(r.path, 260)}"
                     for r in new.repos if (r.id, r.path, r.name) not in known)
    lines.append(f"After the change: template ref {ref(new.template_ref)}; {len(new.repos)} launch repos")
    lines.extend("  Repo: " + repo_line(r) for r in new.repos)
    lines.append(f"Settings digest: {sha}")
    return "\n".join(_ascii_line(line, 300) for line in lines)


def _ts_epoch(ts: str | None, default: float) -> float:
    if not ts:
        return default
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return default


# --- B8c: launch requests (module level: the shapes; the Launcher's B8c block holds the flow) --------------------------------
REQUEST_TTL_S = 24 * 3600.0  # a request expires 24 h after it was made
MAX_OPEN_REQUESTS = 3  # a 4th is refused (429)
REQUEST_KEYS = frozenset({"template", "repo", "brief", "slot", "model", "parent_launch", "claimed_session",
                          "job", "params"})  # C1a: a job id and its typed params (as name=value text)
REQUEST_REQUIRED = frozenset({"template", "repo"})  # (or a job instead of a template: _request_launch)
REQUEST_MAX_STR = 300
REQUEST_PREPARE_KEYS = frozenset({"request_id", "privacy"})
SHORT_ID_RX = re.compile(r"[0-9a-f]{8}")
BRIEF_PREVIEW_LINES = 5
# the step a request's parent must be at ingest (a plausible order: whether it ended, its snapshot, verdict and the fix
# round cap are _link's, at prepare: an implementer may ask for its own review while it still runs, Draft 2 H3)
REQUEST_PARENT_STEPS = {REVIEWER: (IMPLEMENTER, FIX), FIX: (REVIEWER,), CHECKS: (REVIEWER,)}
# Draft 2 H4: a prepare refused for one of these can never pass for this request (its fields, its pins or its line are
# wrong for good), so the request ends as refused_at_approval. Anything else (limit reached, too many pending, no cli,
# presence unavailable, parent running, step running, settings unapproved, ...) leaves it open to try again.
PERMANENT_REFUSALS = frozenset({"not an option", "unknown repo", "no template", "invalid template", "template refused",
                                "invalid brief", "invalid params", "invalid model", "version mismatch", "out of order",
                                "fix round cap", "unknown parent", "no snapshot", "no verdict", "no report",
                                "not passed", "no template ref", "not on the branch", "unknown base",
                                # second review L3: these don't clear by waiting either (a slot held for 24 h otherwise)
                                "settings in base", "review files in commit", "instructions changed", "worktree exists"})
REQUEST_STATUS = {"bad request": 400, "not an option": 400, "requests off": 403, "settings unapproved": 409,
                  "too many requests": 429, "busy": 503}


class RequestRefused(Exception):
    """An ingest request refused with one fixed error string (never a value from the request)."""

    def __init__(self, error: str):
        super().__init__(error)
        self.error, self.status = error, REQUEST_STATUS[error]


@dataclass
class LaunchAsk:
    """One open launch request: only typed values the launch dialog could have picked, and what they were checked at."""
    request_id: str
    template_id: str
    repo_id: str
    brief: str | None
    slot: int | None
    model: str
    parent_launch: str | None
    claimed_session: str | None  # a claim (UUID shape only): anyone with the ingest token can send any uuid
    created_wall: float
    created_ts: str
    base_commit: str  # the launch repo's HEAD at ingest (Draft 2 H1: prepare refuses if it moved)
    template_version: str  # the template's version at ingest (prepare refuses another one: "version mismatch")
    job_params: dict | None = None  # C1a: a job request (template_id is the job id): the typed params it gave

    @property
    def key(self) -> tuple:
        job = None if self.job_params is None else tuple(sorted(self.job_params.items()))
        return (self.template_id, self.repo_id, self.brief, self.slot, self.model, self.parent_launch, job)

    def matches(self, body: Mapping, repo_id: str) -> bool:
        """The raw ingest body names this request (cheap, before any git: the full-book refusal uses it)."""
        if (self.job_params is not None) != ("job" in body):
            return False
        if self.job_params is not None:  # C1a: the same job, repo and param texts
            return body.get("job") == self.template_id and repo_id == self.repo_id and (body.get("params") or {}) \
                == {k: saved_jobs.text_of(v) for k, v in self.job_params.items()}
        parent, mine = body.get("parent_launch"), self.parent_launch
        same_parent = parent is None and mine is None or (
            parent is not None and mine is not None and parent in (mine, short_id(mine)))
        return body.get("template") == self.template_id and repo_id == self.repo_id \
            and body.get("brief") == self.brief and body.get("slot") == self.slot \
            and body.get("model") in (None, self.model) and same_parent

    def params(self) -> dict:
        return {k: v for k, v in (("brief_path", self.brief), ("slot", self.slot)) if v is not None}

    def event_data(self) -> dict:
        return {"request_id": self.request_id, "template_id": self.template_id, "repo": self.repo_id,
                "brief_path": self.brief, "slot": self.slot,
                "model": self.model if schema.MODEL_RX.fullmatch(self.model) else None,
                "parent_launch": self.parent_launch, "claimed_session": self.claimed_session,
                "base_commit": self.base_commit, "template_version": self.template_version, "claimed_by": "agent",
                "job_params": dict(self.job_params) if self.job_params is not None else None}  # C1a


ASK_FIELDS = frozenset(LaunchAsk.__dataclass_fields__)


def job_params_ok(value) -> bool:
    """C1a: a job request's typed params as stored: up to 8 names, each a whole number, a boolean, a label or a commit."""
    return isinstance(value, dict) and len(value) <= saved_jobs.MAX_PARAMS and all(
        isinstance(k, str) and saved_jobs.PARAM_NAME_RX.fullmatch(k) and (
            type(v) is bool or (type(v) is int and saved_jobs.INT_MIN <= v <= saved_jobs.INT_MAX)
            or (isinstance(v, str) and (saved_jobs.LABEL_RX.fullmatch(v) or COMMIT_RX.fullmatch(v))))
        for k, v in value.items())


def ask_from(item) -> LaunchAsk | None:
    """A request read back from the state file, checked like a fresh one's shapes; anything else is dropped."""
    if not isinstance(item, dict) or set(item) not in (ASK_FIELDS, ASK_FIELDS - {"job_params"}):  # (C1a: older files)
        return None
    try:
        ask = LaunchAsk(**item)
    except TypeError:
        return None
    ok = all(isinstance(getattr(ask, k), str) for k in ("request_id", "template_id", "repo_id", "model", "created_ts",
                                                        "base_commit", "template_version")) \
        and UUID_RX.fullmatch(ask.request_id) and TEMPLATE_ID_RX.fullmatch(ask.template_id) \
        and agents_settings.valid_project_hash(ask.repo_id) and (MODEL_ID_RX.fullmatch(ask.model) or (
            (ask.template_id == CHECKS or ask.job_params is not None) and ask.model == "")) \
        and (ask.job_params is None or (job_params_ok(ask.job_params) and ask.brief is None and ask.slot is None
                                        and ask.parent_launch is None)) \
        and COMMIT_RX.fullmatch(ask.base_commit) and SHA256_RX.fullmatch(ask.template_version) \
        and (ask.brief is None or (isinstance(ask.brief, str) and BRIEF_RX.fullmatch(ask.brief) is not None)) \
        and (ask.slot is None or _int_in(ask.slot, 1, 9)) \
        and (ask.parent_launch is None or (isinstance(ask.parent_launch, str) and UUID_RX.fullmatch(ask.parent_launch))) \
        and (ask.claimed_session is None or (isinstance(ask.claimed_session, str)
                                             and UUID_RX.fullmatch(ask.claimed_session))) \
        and _num_in(ask.created_wall, 0, 10 ** 11) \
        and ask.created_ts == now_ts(ask.created_wall)  # review R1: the summary's "made <ts>" is exactly the wall's
    return ask if ok else None


def requests_allowed_by_file(settings: LaunchSettings) -> bool:
    """(second review L4) The settings file says on AND its approved doc says so (and is the doc its sha names). No
    signature check, so a Hello or presence outage never reads as off; a file whose approval never allowed requests does."""
    approval = settings.approved
    return settings.status != "invalid" and settings.requests and approval is not None \
        and approval.doc.get("requests") is True and hmac.compare_digest(doc_sha256(approval.doc), approval.doc_sha256)


def brief_blob_ok(git, repo: Path, commit: str, path: str) -> bool:
    """(second review L2) The brief is a plain file (mode 100644: no symlink, no executable, no submodule) at `commit`,
    and no other path in that tree differs from it only in case (on a case-insensitive checkout the twin could be what
    the run reads). One `git ls-tree -r -z` of the whole tree."""
    done = git(repo, ["ls-tree", "-r", "-z", "--full-tree", "--end-of-options", commit])
    if done.code != 0:
        return False
    folded = path.casefold()
    same = []
    for entry in done.out.split(b"\0"):
        meta, tab, name = entry.partition(b"\t")
        if tab and name.decode("utf-8", "replace").casefold() == folded:
            same.append((meta.split(b" ")[:2], name.decode("utf-8", "replace")))
    return len(same) == 1 and same[0] == ([b"100644", b"blob"], path)


def request_repo(settings: LaunchSettings, value: str) -> Repo | None:
    """Draft 2 H5: a listed repo id, or an absolute path matched with _norm_path against the listed repos."""
    found = settings.repo(value)
    if found is not None:
        return found
    if not os.path.isabs(value) or "\0" in value:
        return None
    return next((r for r in settings.repos if _norm_path(r.path) == _norm_path(value)), None)


def request_run_id(request_id: str) -> str:
    """The run id a request's history events go on: its own (no real session has the request's uuid)."""
    return schema.make_run_id(AGENT_KIND, request_id)


# --- the collector's real wiring ----------------------------------------------------------------------------------------------
def real_cli():
    """() -> (path, version) | None for the real app. Under tests this refuses (RealLaunchRefused)."""
    path = find_cli()
    if path is None:
        return None
    return path, cli_version(path)


class CliFinder:
    """() -> (path, version) | None, for the collector's launcher (second review L8). The exe is looked for on every
    prepare (so a "no cli" is never remembered), and `--version` is asked again only when the exe changes (its path or
    its modification time). The real find and version refuse under tests; tests inject both."""

    def __init__(self, find=None, version=None, stamp=None):
        self._find = find or find_cli
        self._version = version or cli_version
        self._stamp = stamp or (lambda path: os.stat(path).st_mtime_ns)
        self._known: tuple | None = None  # (path, stamp, version)

    def __call__(self):
        path = self._find()
        if path is None:
            self._known = None
            return None
        try:
            stamp = self._stamp(path)
        except OSError:
            return None
        if self._known is None or self._known[0] != path or self._known[1] != stamp:
            self._known = (path, stamp, self._version(path))
        return path, self._known[2]


def dashboard_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def build_for_collector(store_folder: Path, *, salt, emit, presence=None, mc_dir: Path | None = None) -> Launcher:
    """The collector's launcher with the real layers. Refused under tests (RealLaunchRefused): a test builds its own with
    fakes. `presence` is the collector's B1 Presence (None: commit answers 503)."""
    if _under_test():
        raise RealLaunchRefused("the real launcher is not available in tests")
    from .launch_jobs import real_jobs
    cli = CliFinder()
    built = Launcher(Path(store_folder) / LAUNCH_DIR, settings_path=Path(store_folder) / SETTINGS_FILE,
                     dashboard=dashboard_root(), git=GitRunner(), jobs=real_jobs(), cli=cli, presence=presence,
                     emit=emit, hash_value=salt.hash, mc_dir=mc_dir, toolchain=real_toolchain)  # B8b
    built.loops.python = loop_wiring.dashboard_python(dashboard_root())  # C5b: the eval's interpreter (needs pytest)
    built.loops.temp_dirs = (tempfile.gettempdir(),)  # C5b (C7a): hidden-test leftovers swept at the start
    return built


from . import loop_wiring, loops  # noqa: E402 - C5b: loop_wiring imports this module (no cycle at import time)
