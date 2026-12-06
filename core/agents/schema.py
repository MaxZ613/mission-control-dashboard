"""Event schema v1: every field is tagged, the tags are DATA, and a validator enforces them.

Tags (docs/v3-agents-exploration.md section 8):
  M     metadata: stored by default (ids, enums, counts, timestamps, model and tool NAMES). Every M string has an enum or a
        strict regex (character set and length); a value that fails is stored as "other" by the sanitiser, never as given.
  M_ID  identifying metadata: stored only in reduced form, a salted hash ("h:" + 16 hex) or a user label ("l:...").
  C     content: not stored. A C field is accepted only when the event's content_level names it ("opt-in:<fields>").
        The default build has no way to set content_level to anything but "none".

The validator is strict on purpose: unknown fields, a C field under content_level none, a raw M_ID value, a value outside
its enum or regex are all rejected. Its error messages carry the path and the reason only, never the offending value.

Ids are deterministic (UUIDv5 of agent kind, event type and the event type's native key), so re-ingesting anything gives
the same ids and the store's UNIQUE(event_id) drops the duplicates. The store's integer `seq` is the replay cursor.
"""

import math
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass

from . import test_scope

SCHEMA_VERSION = 1
NAMESPACE = uuid.UUID("5f0b1b52-3c1e-5f7e-9a55-6d6973736e63")  # fixed forever: changing it changes every event_id
OTHER = "other"

AGENT_KINDS = frozenset({"claude-code", "antigravity", "codex", "dashboard-sdk", OTHER})
SOURCE_KINDS = frozenset({"claude.transcript", "claude.registry", "claude.desktop-index", "claude.hook",
                          "antigravity.transcript", "pipeline.log", "store.prune", OTHER})
AUTH = frozenset({"file-watch", "hook-token:claude", "sdk", "internal"})  # file-watch = we read it ourselves: unverified
EVENT_TYPES = ("run.started", "run.status", "run.ended", "run.summary", "turn.started", "turn.ended", "tool.started",
               "tool.ended", "usage", "approval.requested", "approval.decided", "error", "note", "run.info")
# A2 additions within schema 1 (additive: new enum values, new optional fields, one new event type "run.info"; nothing that
# A1 wrote changes meaning). Readers built on this module accept them; see docs/briefs/s3-a2-report.md for the list.
STATUS = frozenset({"starting", "working", "waiting_input", "waiting_approval", "idle", "stopping", "ended", "unknown"})
OUTCOME = frozenset({"success", "fail", "cancelled", "interrupted", "abandoned", "unknown"})
LINK = frozenset({"subagent", "side-session", "fork", "resume"})
BILLING = frozenset({"subscription", "api", "credits"})
STOP_REASON = frozenset({"end_turn", "stop_sequence", "max_tokens", "tool_use", "pause_turn", "refusal", OTHER})
# "accept"/"reject" are what real transcripts write (dry run 2026-11-16); kept as stored. projections.decision_class() maps
# them onto allow/deny for readers, so the stored value is never rewritten.
DECISION = frozenset({"allow", "deny", "accept", "reject", "ask", "defer", "timeout", OTHER})
# Closed value sets for fields that look like metadata but could carry free text (a user-defined name, a rule string): each
# value is listed here or becomes "other" (or a hash). Values come from docs/v3-agents-exploration.md section 1.2 and the Claude
# Code docs; a value the vendor adds later shows up as "other" (counted as drift) until it is added here.
PERMISSION_SOURCE = frozenset({"user", "user_temporary", "config", "hook", "classifier", "rule", "policy", "mode", "session", "sdk", "cli", OTHER})
REASON_TYPE = frozenset({"rule", "mode", "classifier", "hook", "prompt", "sandbox", "safetyCheck", "workingDir", "asyncAgent", OTHER})
GRANT_SCOPE = frozenset({"once", "session", "project", "user", "local", "rule", OTHER})
REASON_CODE = frozenset({"tool_denied", "rule_matched", "mode", "classifier", "hook", "timeout", "unknown", "safetyCheck",
                         OTHER})
DENIAL_KIND = frozenset({"automode-blocked", "permission-rule", OTHER})
RULE_SOURCE = frozenset({"userSettings", "projectSettings", "localSettings", "policySettings", "flagSettings", "cliArg",
                         "command", "session", "user", "project", "local", "policy", "cli", OTHER})
ENTRYPOINT = frozenset({"cli", "claude-desktop", "claude-vscode", "sdk-ts", "sdk-py", "sdk-cli", "mcp", "remote",
                        "github-action", OTHER})
PERMISSION_MODE = frozenset({"default", "acceptEdits", "bypassPermissions", "plan", "auto", "dontAsk", OTHER})
STATUS_REASON = frozenset({"startup", "resume", "clear", "compact", "fork", "logout", "process_dead", "entry_removed",
                           "session_replaced", "reopened", OTHER})
ATTRIBUTION = frozenset({"record", "path"})  # where a run attribution came from: the record's own sessionId, or the file path
BUILTIN_TOOLS = frozenset({
    "Agent", "AskUserQuestion", "Bash", "BashOutput", "CronCreate", "CronDelete", "CronList", "Edit", "EnterPlanMode",
    "EnterWorktree", "ExitPlanMode", "ExitWorktree", "Glob", "Grep", "KillShell", "ListMcpResourcesTool", "LSP", "Monitor",
    "MultiEdit", "NotebookEdit", "NotebookRead", "PowerShell", "Read", "ReadMcpResourceTool", "ScheduleWakeup", "SendMessage",
    "Skill", "SlashCommand", "Task", "TaskOutput", "TaskStop", "TeamCreate", "TeamDelete", "TodoWrite", "ToolSearch",
    "WebFetch", "WebSearch", "Write"})
BUILTIN_AGENT_TYPES = frozenset({"general-purpose", "Explore", "Plan", "statusline-setup", "claude-code-guide", "web-fetch",
                                 "output-style-setup", "claude", "fork"})
ERROR_KIND = frozenset({"api", "tool", "harness", "adapter"})
TOOL_ERROR_KIND = frozenset({"denied", "failed", "interrupted", OTHER})
EFFORT = frozenset({"low", "medium", "high", "xhigh", "max", OTHER})
WAITING_FOR = frozenset({"permission prompt", "input needed", "sandbox request", "worker request", "dialog open", OTHER})
CONTROLLABLE = frozenset({"approve", "stop", "interrupt"})  # empty in stage 3
EXIT_REASON = frozenset({"clear", "resume", "logout", "prompt_input_exit", "finished", "process_dead", "entry_removed",
                         "session_replaced", OTHER})
SESSION_KIND = frozenset({"interactive", "background", "headless", "sdk", OTHER})  # the registry's `kind`

ID_RX = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
# model names: a known vendor or family prefix, then name characters. Anything else is "other" (a model field that holds a
# word-shaped project name would otherwise pass as metadata).
MODEL_RX = re.compile(r"^(?:other|(?:claude|gemini|gemma|imagen|gpt|codex|o[0-9]|sonnet|opus|haiku|anthropic|google|openai|mistral|"
                      r"llama|qwen|deepseek|grok)[A-Za-z0-9._:\[\]-]{0,79})$")
# S8: a version is numbers plus at most a known pre-release tag; a free-text suffix ("1.0-<word>") is "other"
VERSION_RX = re.compile(r"^[0-9]{1,4}(\.[0-9]{1,6}){0,3}(-(alpha|beta|rc|dev|preview|canary|nightly)\.?[0-9]{0,6})?$")
HEX_RX = re.compile(r"^[0-9a-f]{8,64}$")
# the desktop app's session id (local_<uuid>): an ID, stored as is (A4's click-to-jump needs it), only if it matches exactly
DESKTOP_ID_RX = re.compile(r"^local_[0-9a-f-]{36}$")
UUID_RX = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TS_RX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
DAY_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLOCK_RX = re.compile(r"^\d{2}:\d{2}:\d{2}$")
COST_BASIS_RX = re.compile(r"^(reported|unknown|estimated:[A-Za-z0-9._-]{1,32})$")
NATIVE_ID_RX = re.compile(r"^(h:[0-9a-f]{16}|[A-Za-z0-9_.:-]{1,160})$")  # an opaque id, or the hash it was reduced to
HASH_RX = re.compile(r"^(h:[0-9a-f]{16}|l:[A-Za-z0-9 _.-]{1,40})$")  # a salted hash, or a user-chosen label
ADAPTER_VERSION_RX = re.compile(r"^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$")
CONTENT_LEVEL_RX = re.compile(r"^(none|opt-in:[a-z_]{1,32}(,[a-z_]{1,32}){0,15})$")
REDACTION_VERSION_RX = re.compile(r"^[0-9]{1,3}$")

MAX_COUNT = 10 ** 15
MAX_DAYS = 400


class SchemaError(ValueError):
    """A schema violation. The message names the field path and the rule, never the value."""

    def __init__(self, path: str, reason: str):
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.reason = reason


@dataclass(frozen=True)
class Field:
    tag: str  # "M" | "M_ID" | "C"
    kind: str  # enum | rx | int | num | bool | ts | hash | list_enum | days | any
    arg: object = None
    required: bool = False


def M(kind, arg=None, required=False):
    return Field("M", kind, arg, required)


def MID(required=False):
    return Field("M_ID", "hash", None, required)


def C():
    return Field("C", "any")


COUNT = (0, MAX_COUNT)
MS = (0, 10 ** 12)

# --- the per-type data tables: field name -> Field. THE tags. -------------------------------------------------------
DATA_FIELDS: dict[str, dict[str, Field]] = {
    "run.started": {
        "session_id": M("rx", UUID_RX), "agent_id": M("rx", ID_RX), "transcript": MID(), "project_label": MID(),
        "branch": MID(), "title": C(), "model": M("rx", MODEL_RX), "effort": M("enum", EFFORT),
        "permission_mode": M("enum", PERMISSION_MODE), "harness_tag": M("rx", ID_RX), "harness_shape_hash": M("rx", HEX_RX),
        "controllable": M("list_enum", CONTROLLABLE), "spawn_depth": M("int", (0, 64)),
        "parent_tool_use_id": M("rx", ID_RX), "agent_type": M("enum_hash", BUILTIN_AGENT_TYPES), "pid": M("int", (0, 2 ** 32)),
        "session_kind": M("enum", SESSION_KIND),
    },
    "run.status": {  # an OBSERVATION (status, waiting_for, ts), not a transition: no "from"
        "status": M("enum", STATUS, True), "waiting_for": M("enum", WAITING_FOR), "reason": M("enum", STATUS_REASON),
        "pid": M("int", (0, 2 ** 32)),  # the observed instance's pid (registry), so a resumed run's new pid is readable
    },
    "run.ended": {
        "outcome": M("enum", OUTCOME, True), "duration_ms": M("int", MS), "exit_reason": M("enum", EXIT_REASON),
        "input": M("int", COUNT), "output": M("int", COUNT), "cache_read": M("int", COUNT),
        "cache_write": M("int", COUNT), "cost_usd": M("num", (0, 10 ** 9)), "cost_basis": M("rx", COST_BASIS_RX),
        "report": C(),
    },
    "run.summary": {  # written by the store when it prunes a run: a DELTA over the pruned events, summed by projections
        "first_ts": M("ts", None, True), "events": M("int", COUNT, True), "input": M("int", COUNT, True),
        "output": M("int", COUNT, True), "cache_read": M("int", COUNT, True), "cache_write": M("int", COUNT, True),
        "replaces_through_seq": M("int", COUNT, True), "tool_calls": M("int", COUNT, True), "errors": M("int", COUNT, True), "outcome": M("enum", OUTCOME, True),
        "model": M("rx", MODEL_RX), "days": M("days", None, True),
    },
    "turn.started": {"turn": M("int", COUNT), "prompt": C()},
    "turn.ended": {"turn": M("int", COUNT), "stop_reason": M("enum", STOP_REASON, True), "duration_ms": M("int", MS),
                   "final_message": C()},
    "tool.started": {"tool_use_id": M("rx", ID_RX, True), "tool": M("enum_hash", BUILTIN_TOOLS, True), "tool_input": C(),
                     "file_path": C(), "label_call": M("bool")},  # (5.2 TL fix round 2: a turn label's own call)
    "tool.ended": {"tool_use_id": M("rx", ID_RX, True), "ok": M("bool", None, True), "duration_ms": M("int", MS),
                   "interrupted": M("bool"), "error_kind": M("enum", TOOL_ERROR_KIND), "tool_output": C()},
    "usage": {
        "model": M("rx", MODEL_RX, True), "input": M("int", COUNT, True), "output": M("int", COUNT, True),
        "cache_read": M("int", COUNT, True), "cache_write": M("int", COUNT, True), "thinking": M("int", COUNT),
        "native_request_id": M("rx", ID_RX), "cost_usd": M("num", (0, 10 ** 9)),
        "cost_basis": M("rx", COST_BASIS_RX, True), "billing": M("enum", BILLING, True),
    },
    "approval.requested": {"approval_id": M("rx", ID_RX, True), "tool_use_id": M("rx", ID_RX), "tool": M("enum_hash", BUILTIN_TOOLS),
                           "expires_at": M("ts"), "summary": C(), "suggestions": C()},
    "approval.decided": {
        "approval_id": M("rx", ID_RX), "tool_use_id": M("rx", ID_RX), "decision": M("enum", DECISION, True),
        "source": M("enum", PERMISSION_SOURCE), "scope": M("enum", GRANT_SCOPE), "reason_type": M("enum", REASON_TYPE),
        "rule_source": M("enum", RULE_SOURCE), "reason_code": M("enum", REASON_CODE), "denial_kind": M("enum", DENIAL_KIND),
        "reason": C(),
    },
    "error": {"kind": M("enum", ERROR_KIND, True), "status": M("int", (100, 599)), "attempt": M("int", (0, 1000)),
              "max_attempts": M("int", (0, 1000)), "retry_in_ms": M("int", MS), "fatal": M("bool"), "message": C()},
    "note": {"project_tag": MID(), "agent_tag": MID(), "line_ts": M("rx", CLOCK_RX), "text": C()},
    # enrichment of a run from the desktop session index: an OBSERVATION of the run's attributes and family; the latest by
    # (ts, seq) wins in projections. Family links are in the envelope (parent_run_id + link, root_run_id) when the related
    # session could be resolved, and always as desktop ids here, so a projection can resolve them later.
    "run.info": {
        "desktop_id": M("rx", DESKTOP_ID_RX, True), "model": M("rx", MODEL_RX), "effort": M("enum", EFFORT),
        "permission_mode": M("enum", PERMISSION_MODE), "archived": M("bool"), "completed_turns": M("int", COUNT),
        "created_ts": M("ts"), "last_activity_ts": M("ts"), "parent_desktop_id": M("rx", DESKTOP_ID_RX),
        "root_desktop_id": M("rx", DESKTOP_ID_RX), "parent_link": M("enum", LINK), "chain_depth": M("int", (0, 1000)), "side_session": M("bool"),
        "wake_parent": M("bool"), "title": C(),
        "last_focused_ts": M("ts"),  # 5.2 (desktop index 1.3.0): when the user last switched into the chat (Your turn)
    },
}

# A6 additions within schema 1 (additive, one block; docs/briefs/s3-a6-report.md). ENVELOPE below is built after this, so it
# picks up the new source kind.
#  - "antigravity.summaries": the Antigravity run index (conversation_summaries.db) is its own source;
#  - usage.cache_write_1h: the part of cache_write written to the 1-hour cache (Claude prices it higher than the 5-minute
#    cache); absent means all of cache_write is 5-minute.
#  - usage.speed / service_tier / inference_geo: Claude's request type, closed lists from a shape probe (every real value
#    was "standard" / "standard" / "global"); anything else is "other". The pricer prices only the standard type.
#  - USAGE_FILL_FIELDS: optional usage fields a later adapter version adds; the store fills them into an already stored
#    usage event (same id) once, when they are absent or null there, and never changes a value (A6 review S3).
SOURCE_KINDS = SOURCE_KINDS | {"antigravity.summaries"}
SPEED = frozenset({"standard", OTHER})
SERVICE_TIER = frozenset({"standard", OTHER})
INFERENCE_GEO = frozenset({"global", OTHER})
DATA_FIELDS["usage"]["cache_write_1h"] = M("int", COUNT)
DATA_FIELDS["usage"]["speed"] = M("enum", SPEED)
DATA_FIELDS["usage"]["service_tier"] = M("enum", SERVICE_TIER)
DATA_FIELDS["usage"]["inference_geo"] = M("enum", INFERENCE_GEO)
USAGE_FILL_FIELDS = ("cache_write_1h", "speed", "service_tier", "inference_geo")
#  - run.started.subagent_type / model_tier: an Antigravity subagent's type (subagentDescriptor.typeName, a closed list from a
#    shape probe) and the model tier its parent's invoke_subagent call states (args.Model). The assumed-model pricer reads
#    them; the free-text role never is stored.
#  - cost_basis gains estimated-tier:<ver> (a stated tier mapped to a model by setting) and estimated-assumed:<ver> (a model
#    assumed from the run's place: orchestrator, solo or subagent).
SUBAGENT_TYPES = frozenset({"image-generator", "self", "research", "coder", "teamwork_preview", "teamwork_preview_auditor",
                            "teamwork_preview_challenger", "teamwork_preview_explorer", "teamwork_preview_orchestrator",
                            "teamwork_preview_reviewer", "teamwork_preview_spec_miner", "teamwork_preview_victory_auditor",
                            "teamwork_preview_worker", OTHER})
MODEL_TIERS = frozenset({"pro", "flash", "flash_lite", "inherit", OTHER})
DATA_FIELDS["run.started"]["subagent_type"] = M("enum", SUBAGENT_TYPES)
DATA_FIELDS["run.started"]["model_tier"] = M("enum", MODEL_TIERS)
COST_BASIS_RX = re.compile(r"^(reported|unknown|estimated(?:-tier|-assumed)?:[A-Za-z0-9._-]{1,32})$")
for _fields in DATA_FIELDS.values():
    if "cost_basis" in _fields:
        _fields["cost_basis"] = Field(_fields["cost_basis"].tag, "rx", COST_BASIS_RX, _fields["cost_basis"].required)

# The native key each event type is deduplicated on (what the string given to make_event_id is made of).
NATIVE_KEY: dict[str, str] = {
    "run.started": "run_id", "run.status": "run_id:ts:status:waiting_for (spaces as _)",
    "run.ended": "run_id (transcript subagents); run_id:pid:procStart (registry: one per process instance, so a resumed run "
                 "can end again)",
    "run.info": "run_id:sha256 of the stored data and envelope links (16 hex): an unchanged index file adds nothing",
    "run.summary": "run_id:index (the store's own counter)", "turn.started": "record uuid",
    "turn.ended": "message.id, else the record uuid (one API response is split over several records)",
    "tool.started": "tool_use_id", "tool.ended": "tool_use_id", "usage": "message.id alone (across all files)",
    "approval.requested": "approval_id", "approval.decided": "record uuid", "error": "record uuid",
    "note": "line_ts:project_tag:agent_tag",
}

ENVELOPE: dict[str, object] = {
    "schema": M("int", (1, 1000), True), "event_id": M("rx", UUID_RX, True),
    "source": {"kind": M("enum", SOURCE_KINDS, True), "adapter_version": M("rx", ADAPTER_VERSION_RX, True),
               "cursor": MID(), "native_id": M("rx", NATIVE_ID_RX, True),
               "auth": M("enum", AUTH, True)},
    "ts": M("ts", None, True), "observed_ts": M("ts", None, True),
    "agent": {"kind": M("enum", AGENT_KINDS, True), "version": M("rx", VERSION_RX), "entrypoint": M("enum", ENTRYPOINT)},
    "attribution": M("enum", ATTRIBUTION, True),
    "run_id": M("rx", UUID_RX, True), "parent_run_id": M("rx", UUID_RX), "root_run_id": M("rx", UUID_RX, True),
    "link": M("enum", LINK), "retry_of_run_id": M("rx", UUID_RX), "type": M("enum", frozenset(EVENT_TYPES), True),
    "content_level": M("rx", CONTENT_LEVEL_RX, True),
    "redaction": {"version": M("rx", REDACTION_VERSION_RX, True), "hits": M("int", (0, 10 ** 6), True)},
}

# --- A5 additions within schema 1 (one block; additive: an optional envelope field and an optional error field) -----------
# source.claim: the collector's cross-check of a hook event (auth hook-token:claude) at ingest. "live": the registry had a live
# instance of the session; "dead": the session is known (registry or transcripts) but not live; "unknown": never seen.
# Projections ignore events whose claim is not "live" (docs/v3-collector-channel.md section 11.3). File-watch events have none.
CLAIM = frozenset({"live", "dead", "unknown"})
# StopFailure's `error`: Claude Code's own error-kind enum (2.1.321), never the error text
HOOK_ERROR_TYPE = frozenset({"authentication_failed", "oauth_org_not_allowed", "account_on_hold", "verification_required",
                             "billing_error", "rate_limit", "overloaded", "invalid_request", "model_not_found",
                             "server_error", "unknown", "max_output_tokens", "cloud_credential_error", OTHER})
ENVELOPE["source"]["claim"] = M("enum", CLAIM)
DATA_FIELDS["error"]["error_type"] = M("enum", HOOK_ERROR_TYPE)

# --- A3b additions within schema 1 (one block; additive: one new event type) -----------------------------------------------
# run.title: an OBSERVATION of a run's title (a `C` field: stored only while the user's titles opt-in is on, with
# content_level "opt-in:title"; turning the opt-in off deletes every run.title and strips every other stored title). The
# latest by (ts, seq) wins in readers; a desktop session's run.info.title (the desktop app's own title) wins over these.
# Sources: a transcript's custom-title / agent-name line, Antigravity's DB title column. The native key holds a SALTED hash
# of the title (never the text, never an unsalted digest), so a re-read adds nothing and a rename is a new observation.
TITLE_SOURCES = frozenset({"custom-title", "agent-name", "antigravity-db"})
EVENT_TYPES = EVENT_TYPES + ("run.title",)
DATA_FIELDS["run.title"] = {"title": C(), "title_source": M("enum", TITLE_SOURCES, True)}
NATIVE_KEY["run.title"] = "run_id:title_source:ts:salted title hash (transcripts), run_id:title_source:salted title hash (DB)"
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)
TITLE_LEVEL = "opt-in:title"  # the content_level of an event that carries a title

# --- A3d additions within schema 1 (one block; additive: one agent kind, one source kind, one event type) -------------------
# claude-code-3p: the user's enterprise Claude desktop install (%LOCALAPPDATA%\Claude-3p, API-billed). Its own agent kind,
# so its run ids (UUIDv5 of kind and session id), the billing lookup (keyed by kind) and the UI label all tell it apart.
# claude.usage-ledger: that install's daily usage ledger (local-agent-mode-sessions\<acct>\<org>\usage-ledger\*.ndjson).
# usage.reported: one ledger line, NUMBERS ONLY (the app's own token counts, summed over the line's models; the model names,
# session ids, tool names and every other string are never stored). It is the instance's reported usage, shown BESIDE the
# transcript estimate, never added to it (the same requests are in both). Its run is a per-ledger pseudo run that the
# projections ignore (it is no session: never on the board, in attention or in the projects list).
AGENT_KIND_3P = "claude-code-3p"
AGENT_KINDS = AGENT_KINDS | {AGENT_KIND_3P}
SOURCE_KINDS = SOURCE_KINDS | {"claude.usage-ledger"}
EVENT_TYPES = EVENT_TYPES + ("usage.reported",)
DATA_FIELDS["usage.reported"] = {
    "input": M("int", COUNT, True), "output": M("int", COUNT, True), "cache_read": M("int", COUNT, True),
    "cache_write": M("int", COUNT, True), "cache_write_1h": M("int", COUNT), "web_search": M("int", COUNT),
    "models": M("int", (0, 64), True), "error": M("bool"), "cost_usd": M("num", (0, 10 ** 9)),
    "cost_basis": M("rx", COST_BASIS_RX, True), "billing": M("enum", BILLING, True),
}
# run.info.instance: "enterprise" when the index entry is the enterprise install's. Its Code-tab sessions write their
# transcripts to the shared ~/.claude (agent kind claude-code, run ids fixed at ingest), so the index entry is the only
# thing that says which install a session belongs to: readers count such a run (and its subagents) as the enterprise
# install's, for good (a later entry without the field, or none, never unmarks it).
INSTANCES = frozenset({"enterprise"})
DATA_FIELDS["run.info"]["instance"] = M("enum", INSTANCES)
NATIVE_KEY["usage.reported"] = "ledger key:line ts:sha256 of the line's stored numbers (16 hex): a re-read adds nothing"
ENVELOPE["source"]["kind"] = M("enum", SOURCE_KINDS, True)
ENVELOPE["agent"]["kind"] = M("enum", AGENT_KINDS, True)
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)

# --- A8 additions within schema 1 (one block; additive: one optional usage field, one title source) -------------------------
# usage.images: billed images in a usage event (the user's decision, 2026-11-17: Antigravity's image-generator calls
# generate_image on imagen-3.0-generate-002, one successful call = one image). An image usage event has zero tokens and the
# image model; the pricer prices it per image. MODEL_RX (above) gained the "imagen" prefix for it.
# ai-title: Claude's automatic session title (the transcript's ai-title line), read under exactly the custom-title rules
# (titles opt-in ON only, hidden at semi and full); readers let any other title source win over it.
MAX_IMAGES = 10 ** 6  # images in one usage event: the schema, the pricer and the API all hold to it
DATA_FIELDS["usage"]["images"] = M("int", (0, MAX_IMAGES))
AUTO_TITLE_SOURCES = frozenset({"ai-title"})
TITLE_SOURCES = TITLE_SOURCES | AUTO_TITLE_SOURCES
DATA_FIELDS["run.title"]["title_source"] = M("enum", TITLE_SOURCES, True)

# --- B4 additions within schema 1 (one block; additive: one event type, one enum, four permission sources) ----------------
# turn.prompted: a hook UserPromptSubmit, kept as an EVENT ONLY (the prompt, the session title, the prompt id and every other
# field are dropped in the forwarder and again in the handler). `source` says who authored the prompt (Claude Code 2.1.326's
# own enum: `user` from the composer, `sdk` from -p / the SDK, `system` for peer, channel or task messages and
# auto-continuation, and the three wake-ups); any other value is "other", and an absent source stays absent. Readers
# (core/agents/your_turn.py) treat `user` and absent as the user's prompt, everything else as machine-driven.
# PERMISSION_SOURCE: B0's schema request: values Claude Code writes that were stored as "other" until now.
PROMPT_SOURCE = frozenset({"user", "sdk", "system", "loop_wakeup", "schedule_wakeup", "poll_event", OTHER})
EVENT_TYPES = EVENT_TYPES + ("turn.prompted",)
DATA_FIELDS["turn.prompted"] = {"source": M("enum", PROMPT_SOURCE)}
NATIVE_KEY["turn.prompted"] = "run_id:hook:UserPromptSubmit:receive ts (the collector's clock: the payload has no time)"
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)
PERMISSION_SOURCE = PERMISSION_SOURCE | {"user_permanent", "user_reject", "user_abort", "unknown"}
DATA_FIELDS["approval.decided"]["source"] = M("enum", PERMISSION_SOURCE)

# --- Stage 4 hand-check fixes within schema 1 (one block; additive: one title source, wider native keys) ------------------
# subagent-description: a Claude Code subagent's task description (its meta.json `description`, the short text the parent
# gave when it started the subagent), read under exactly the custom-title rules (titles opt-in ON only, clean_title,
# hidden at semi and full). Keyed run_id:subagent-description:salted title hash (no time: one file, one current value).
# run.ended of a subagent: ONE PER FINISH, so a subagent that is resumed (SendMessage) and finishes again ends again. The
# transcript's end is keyed by the transcript time it was seen at, the hook's by its receipt time; a re-read of the same
# transcript gives the same key, so it adds nothing.
TITLE_SOURCES = TITLE_SOURCES | {"subagent-description"}
DATA_FIELDS["run.title"]["title_source"] = M("enum", TITLE_SOURCES, True)
NATIVE_KEY["run.ended"] = ("run_id:end:transcript ts (transcript subagents, one per finish; before the hand-check fixes "
                           "the run_id alone); run_id:hook:SubagentStop:receive ts (hooks; before: without the ts); "
                           "run_id:pid:procStart (registry: one per process instance, so a resumed run can end again)")
NATIVE_KEY["run.title"] = NATIVE_KEY["run.title"] + ", run_id:subagent-description:salted title hash (subagent meta.json)"

# --- B7 additions within schema 1 (one block; additive: one source kind, three event types, a "check" field kind) ---------
# The launcher's owned `claude -p` runs (core/agents/launcher.py). Every event is keyed by the LAUNCH id (its own uuid), so
# none can collide with a transcript adapter's event of the same run under make_event_id's INSERT-OR-IGNORE. No content:
# never a prompt, stdout, stderr or tool input; paths are project-relative or salted hashes; tool names are built-in or hashed.
#  - run.launched (on the run id `make_run_id("claude-code", session_id)`, the transcript adapter's own id for that session):
#    what was started, from which template version, with which typed params, base commit, limits and resume link.
#  - launch.stop_requested: who asked for a stop (the user's Stop, or a limit).
#  - launch.ended: the outcome (OUTCOME), why it ended (END_REASON), and the numbers and names read from the result.
# "check" fields carry a small structure validated by a function (arg) that answers True for a valid value.
SOURCE_KINDS = SOURCE_KINDS | {"launcher"}
LAUNCH_TYPES = ("run.launched", "launch.stop_requested", "launch.ended")
EVENT_TYPES = EVENT_TYPES + LAUNCH_TYPES
END_REASON = frozenset({"completed", "stopped", "limit", "lost", "error"})
STOP_BY = frozenset({"user", "limit"})
RESULT_SUBTYPE = frozenset({"success", "error_max_turns", "error_during_execution", "error_max_budget_usd",
                            "error_max_structured_output_retries", OTHER})
SHA256_HEX_RX = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RX = re.compile(r"^[0-9a-f]{40}$")
TEMPLATE_ID_RX = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_SEG = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"
BRIEF_PATH_RX = re.compile(rf"^docs/briefs/(?:{_SEG}/){{0,4}}{_SEG}\.md$")
REL_PATH_RX = re.compile(rf"^(?:{_SEG}/){{0,15}}{_SEG}$")


def _launch_params(value) -> bool:
    if not isinstance(value, dict) or set(value) - {"brief_path", "slot"}:
        return False
    brief, slot = value.get("brief_path"), value.get("slot")
    return (brief is None or (isinstance(brief, str) and BRIEF_PATH_RX.fullmatch(brief) is not None
                              and "/../" not in f"/{brief}/")) \
        and (slot is None or (type(slot) is int and 1 <= slot <= 9))


def _launch_limits(value) -> bool:
    return isinstance(value, dict) and set(value) == {"wall_s", "max_runs"} \
        and type(value["wall_s"]) is int and 60 <= value["wall_s"] <= 86_400 \
        and type(value["max_runs"]) is int and 1 <= value["max_runs"] <= 64


def _denied_map(value) -> bool:
    return isinstance(value, dict) and len(value) <= 64 and all(
        isinstance(k, str) and (k in BUILTIN_TOOLS or HASH_RX.fullmatch(k)) and type(n) is int and 1 <= n <= 10 ** 6
        for k, n in value.items())


DATA_FIELDS["run.launched"] = {
    "launch_id": M("rx", UUID_RX, True), "template_id": M("rx", TEMPLATE_ID_RX, True),
    "template_version": M("rx", SHA256_HEX_RX, True), "pipeline_id": M("rx", ID_RX), "step": M("rx", ID_RX),
    "params": M("check", _launch_params), "base_commit": M("rx", COMMIT_RX, True), "branch": MID(), "repo": MID(True),
    "cli_version": M("rx", VERSION_RX), "model": M("rx", MODEL_RX), "permission_mode": M("enum", PERMISSION_MODE, True),
    "max_turns": M("int", (1, 1000)), "limits": M("check", _launch_limits, True),
    "resumed_from_launch": M("rx", UUID_RX), "fix_round": M("int", (0, 100)),
    "controllable": M("list_enum", CONTROLLABLE), "session_id": M("rx", UUID_RX, True),
    "may_run_commands": M("bool", None, True),
}
DATA_FIELDS["launch.stop_requested"] = {"launch_id": M("rx", UUID_RX, True), "by": M("enum", STOP_BY, True)}
DATA_FIELDS["launch.ended"] = {
    "launch_id": M("rx", UUID_RX, True), "outcome": M("enum", OUTCOME, True), "end_reason": M("enum", END_REASON, True),
    "num_turns": M("int", COUNT), "total_cost_usd": M("num", (0, 10 ** 6)), "duration_ms": M("int", MS),
    "is_error": M("bool"), "subtype": M("enum", RESULT_SUBTYPE), "denied": M("check", _denied_map),
    "report_path": M("rx", REL_PATH_RX), "report_exists": M("bool"), "session_id": M("rx", UUID_RX),
}
NATIVE_KEY["run.launched"] = "launch:<launch_id>"
NATIVE_KEY["launch.stop_requested"] = "launch:<launch_id>:stop:<by> (one per launch and asker)"
NATIVE_KEY["launch.ended"] = "launch:<launch_id>:ended (one per launch; on the run id the result names)"
ENVELOPE["source"]["kind"] = M("enum", SOURCE_KINDS, True)
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)

# --- B8a additions within schema 1 (one block; additive: two event types, pipeline fields) -------------------------------
# docs/briefs/s4-b8-templates.md "Draft 2", B8a. A pipeline (implementer -> second reviewer -> fix round -> reviewer ... ->
# stage-end checks) groups launches by `pipeline_id` (a uuid the launcher makes for an implementer); each launch names its
# `parent_launch` and its `step` (the template id). Both new types are keyed by the launch id and carry the AGENT's claim
# (`claimed_by: "agent"`), never the dashboard's: a reviewer's verdict file and a fix round's result file are written by
# the agent. Numbers and enums only: never the file's bytes.
#  - review.verdict (a second-reviewer launch): pass | changes | fail, or missing | invalid when the file was absent or
#    refused; the finding counts per severity when it parsed.
#  - fix.reported (a fix-round launch): reported | missing | invalid, with the fixed and skipped counts when it parsed.
REVIEW_TYPES = ("review.verdict", "fix.reported")
LAUNCH_TYPES = LAUNCH_TYPES + REVIEW_TYPES  # (the API feeds every launch-keyed type to its launch state)
EVENT_TYPES = EVENT_TYPES + REVIEW_TYPES
VERDICT = frozenset({"pass", "changes", "fail", "missing", "invalid"})
FIX_STATUS = frozenset({"reported", "missing", "invalid"})
CLAIMED_BY = frozenset({"agent"})
MAX_FINDINGS = 999


def _findings(value) -> bool:
    return isinstance(value, dict) and set(value) == {"high", "medium", "low"} \
        and all(type(n) is int and 0 <= n <= MAX_FINDINGS for n in value.values())


DATA_FIELDS["run.launched"] = {**DATA_FIELDS["run.launched"], "parent_launch": M("rx", UUID_RX),
                               "diff_base": M("rx", COMMIT_RX)}
DATA_FIELDS["launch.ended"] = {**DATA_FIELDS["launch.ended"], "snapshot_commit": M("rx", COMMIT_RX)}
DATA_FIELDS["review.verdict"] = {
    "launch_id": M("rx", UUID_RX, True), "verdict": M("enum", VERDICT, True), "findings": M("check", _findings),
    "claimed_by": M("enum", CLAIMED_BY, True),
}
DATA_FIELDS["fix.reported"] = {
    "launch_id": M("rx", UUID_RX, True), "status": M("enum", FIX_STATUS, True),
    "fixed": M("int", (0, MAX_FINDINGS)), "skipped": M("int", (0, MAX_FINDINGS)), "claimed_by": M("enum", CLAIMED_BY, True),
}
NATIVE_KEY["review.verdict"] = "launch:<launch_id>:verdict (one per reviewer launch)"
NATIVE_KEY["fix.reported"] = "launch:<launch_id>:fix (one per fix-round launch)"
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)

# --- B8c additions within schema 1 (one block; additive: two event types) -------------------------------------------------
# docs/briefs/s4-b8c-requests.md. An agent may ASK for a launch (POST /ingest/launch-request, the ingest token); nothing runs
# until the user approves it with the normal Hello launch. History only (the launcher holds the open requests): each event
# is on the run id `make_run_id("claude-code", request_id)` (no real session has it), keyed by the request id, and carries
# typed fields only (ids, a template id, a brief path from the options list, a slot, a model, enums). Never free text.
#  - launch.requested: what was asked (the claimed session is a claim: any same-user agent can send any uuid).
#  - launch.request_ended: approved (with the launch id) | dismissed | expired | refused_at_approval | requests_off | over_cap (a state file past the cap of 3).
REQUEST_TYPES = ("launch.requested", "launch.request_ended")
LAUNCH_TYPES = LAUNCH_TYPES + REQUEST_TYPES  # (the API's launch state skips them: no launch item is made from a request)
EVENT_TYPES = EVENT_TYPES + REQUEST_TYPES
REQUEST_END_REASON = frozenset({"approved", "dismissed", "expired", "refused_at_approval", "requests_off", "over_cap"})
DATA_FIELDS["launch.requested"] = {
    "request_id": M("rx", UUID_RX, True), "template_id": M("rx", TEMPLATE_ID_RX, True), "repo": MID(True),
    "brief_path": M("rx", BRIEF_PATH_RX), "slot": M("int", (1, 9)), "model": M("rx", MODEL_RX),
    "parent_launch": M("rx", UUID_RX), "claimed_session": M("rx", UUID_RX), "base_commit": M("rx", COMMIT_RX),
    "template_version": M("rx", SHA256_HEX_RX), "claimed_by": M("enum", CLAIMED_BY, True),
}
DATA_FIELDS["launch.request_ended"] = {
    "request_id": M("rx", UUID_RX, True), "reason": M("enum", REQUEST_END_REASON, True), "launch_id": M("rx", UUID_RX),
}
NATIVE_KEY["launch.requested"] = "request:<request_id> (one per request)"
NATIVE_KEY["launch.request_ended"] = "request:<request_id>:ended (one per request)"
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)

# --- Stage 4 display fix round (additive within schema 1) --------------------------------------------------------------------
# run.launched names the launch REPO's project: the salted hash of projects.project_key(repo folder), the same value the
# transcript adapter would store for a session in that folder. The API names a launched run (a resume, their subagents) by
# it: since B8a the worktree sits under %LOCALAPPDATA%, so its own cwd is no project of the user's.
DATA_FIELDS["run.launched"] = {**DATA_FIELDS["run.launched"], "project": MID()}


# --- B8b additions within schema 1 (one block; additive: an agent kind, a source kind, an auth, a link, five event types) ---
# docs/briefs/s4-b8b-scores.md. Scores, script runs and the stage-end checks.
#  - agent kind "script": a run that is a script, not an agent. Either the launcher's stage-end checks (source "launcher",
#    auth "internal") or a client's loop through POST /ingest/report (source "script.client", auth "ingest-token": any
#    holder of the ingest token can create such runs). A loop's iterations are its children (link "iteration").
#  - run.started.script_name: the script's own name (label characters only); readers mask it like a title at semi and full.
#  - eval.score: one score. `source` says who ran it: "dashboard" (the collector ran the commands and parsed the counts from
#    the run's own output; the code under test is agent-written) or "client" (the ingest client's own claim). Numbers, enums
#    and names only; item_key is the client's sha256 HMACed with the salt (an M_ID); never the item, never output text.
#  - harness.proposed / .accepted / .rejected: a harness version and its diff numbers. Only proposed comes from a client.
#  - checks.command: one command of a stage-end-checks launch (its symbolic argv, exit code, counts parsed from its output).
# run.launched gains `kind` (agent | script), and its permission_mode is no longer required (a script has none).
AGENT_KIND_SCRIPT = "script"
AGENT_KINDS = AGENT_KINDS | {AGENT_KIND_SCRIPT}
SOURCE_KINDS = SOURCE_KINDS | {"script.client"}
AUTH = AUTH | {"ingest-token"}
LINK = LINK | {"iteration"}
SCORE_TYPES = ("eval.score",)
HARNESS_TYPES = ("harness.proposed", "harness.accepted", "harness.rejected")
CHECKS_TYPES = ("checks.command",)
LAUNCH_TYPES = LAUNCH_TYPES + CHECKS_TYPES  # (launch-keyed: the API feeds it to the launch state)
EVENT_TYPES = EVENT_TYPES + SCORE_TYPES + HARNESS_TYPES + CHECKS_TYPES
SCORE_SOURCE = frozenset({"dashboard", "client"})
SPLIT = frozenset({"train", "dev", "test", "holdout"})
DIRECTION = frozenset({"higher", "lower"})
LAUNCH_KIND = frozenset({"agent", "script"})
PARSED_FROM = frozenset({"run_output"})
LABEL_RX = re.compile(r"^[A-Za-z0-9 _.-]{1,40}$")  # a user label's characters (HASH_RX's l: part)
METRIC_NAME_RX = re.compile(r"^[a-z0-9_]{1,40}$")
DATASET_ID_RX = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
DATASET_VERSION_RX = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
ARGV_TOKEN_RX = re.compile(r"^[A-Za-z0-9_.:=@{}/+-]{1,80}$")  # a symbolic argv token: {python}, -m, pytest, --offline
COMMAND_NAME_RX = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MAX_METRICS = 32
MAX_METRIC_VALUE = 10 ** 12
MAX_ITERATIONS = 1000


def _metrics(value) -> bool:
    return isinstance(value, dict) and 1 <= len(value) <= MAX_METRICS and all(
        isinstance(k, str) and METRIC_NAME_RX.fullmatch(k) and not isinstance(v, bool) and isinstance(v, (int, float))
        and -MAX_METRIC_VALUE <= v <= MAX_METRIC_VALUE and math.isfinite(v) for k, v in value.items())
    # (b9b B5: the range comes first, so a huge int is refused before isfinite would raise OverflowError on it)


def _checks(value) -> bool:
    return isinstance(value, dict) and len(value) <= MAX_METRICS and all(
        isinstance(k, str) and METRIC_NAME_RX.fullmatch(k) and type(v) is bool for k, v in value.items())


def _argv(value) -> bool:
    return isinstance(value, list) and 1 <= len(value) <= 24 and all(
        isinstance(t, str) and ARGV_TOKEN_RX.fullmatch(t) for t in value)


def _counts(value) -> bool:
    return isinstance(value, dict) and len(value) <= 8 and all(
        isinstance(k, str) and METRIC_NAME_RX.fullmatch(k) and type(n) is int and 0 <= n <= 10 ** 7
        for k, n in value.items())


def _score_cross(data: dict) -> None:
    """eval.score: the primary metric is one of its metrics."""
    primary = data.get("primary")
    if primary is not None and primary not in (data.get("metrics") or {}):
        raise SchemaError("data.primary", "not one of the metrics")


DATA_FIELDS["run.started"] = {**DATA_FIELDS["run.started"], "script_name": M("rx", LABEL_RX)}
DATA_FIELDS["run.launched"] = {**DATA_FIELDS["run.launched"], "kind": M("enum", LAUNCH_KIND),
                               "permission_mode": M("enum", PERMISSION_MODE)}
DATA_FIELDS["eval.score"] = {
    "source": M("enum", SCORE_SOURCE, True), "dataset_id": M("rx", DATASET_ID_RX, True),
    "dataset_version": M("rx", DATASET_VERSION_RX), "split": M("enum", SPLIT), "metrics": M("check", _metrics, True),
    "checks": M("check", _checks), "primary": M("rx", METRIC_NAME_RX), "direction": M("enum", DIRECTION),
    "item_key": MID(), "slice": M("rx", LABEL_RX), "artifact_path": M("rx", REL_PATH_RX),
    "artifact_hash": M("rx", SHA256_HEX_RX), "launch_id": M("rx", UUID_RX), "parsed_from": M("enum", PARSED_FROM),
}
_HARNESS = {"harness_version": M("rx", SHA256_HEX_RX, True), "parent_version": M("rx", SHA256_HEX_RX),
            "files": M("int", (0, 10 ** 6)), "added": M("int", (0, 10 ** 8)), "removed": M("int", (0, 10 ** 8))}
for _t in HARNESS_TYPES:
    DATA_FIELDS[_t] = dict(_HARNESS)
DATA_FIELDS["checks.command"] = {
    "launch_id": M("rx", UUID_RX, True), "index": M("int", (0, 15), True), "name": M("rx", COMMAND_NAME_RX, True),
    "check": M("bool", None, True), "argv": M("check", _argv, True), "exit_code": M("int", (-(2 ** 31), 2 ** 32)),
    "timed_out": M("bool"), "skipped": M("bool"), "duration_ms": M("int", MS), "counts": M("check", _counts),
    "parsed_from": M("enum", PARSED_FROM),
}
CROSS_CHECKS = {"eval.score": _score_cross}  # per-type checks across fields, run after the field checks
NATIVE_KEY["eval.score"] = ("run:<run_id>:score:<n> (the collector's count of the run's scores); launch:<launch_id>:score "
                            "(a stage-end-checks launch: one)")
for _t in HARNESS_TYPES:
    NATIVE_KEY[_t] = f"run:<run_id>:{_t} (one per run)"
NATIVE_KEY["checks.command"] = "launch:<launch_id>:command:<index> (one per command)"

# --- stage 5.1 C1a: saved jobs (docs/v5-stage5-1-plan.md section 3) -----------------------------------------------------------
# A job is a script launch (agent kind "script", run.launched kind "script"): run.launched gains `job` (its env, where its
# code came from and its typed params: whole numbers, booleans, labels and commits only, never a path), launch.ended gains
# `job_summary` (the job's summary file read through its allowlist: numbers, booleans and labels) and `job_summary_state`
# (how that file read), and launch.requested gains `job_params` (a job request's params). No output text anywhere.
JOB_ENV = frozenset({"sandbox", "real"})
JOB_WHERE = frozenset({"export", "worktree"})
JOB_SUMMARY_STATE = frozenset({"ok", "missing", "invalid", "oversized"})
JOB_PARAM_NAME_RX = re.compile(r"^[a-z][a-z_]{0,31}$")
JOB_LABEL_RX = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")
JOB_FIELD_RX = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def _job_params(value) -> bool:
    return isinstance(value, dict) and len(value) <= 8 and all(
        isinstance(k, str) and JOB_PARAM_NAME_RX.fullmatch(k) and (
            type(v) is bool or (type(v) is int and 0 <= v <= 1_000_000)
            or (isinstance(v, str) and (JOB_LABEL_RX.fullmatch(v) or COMMIT_RX.fullmatch(v))))
        for k, v in value.items())


def _job_launch(value) -> bool:
    return isinstance(value, dict) and set(value) == {"env", "where", "params"} and value["env"] in JOB_ENV \
        and value["where"] in JOB_WHERE and _job_params(value["params"])


def _job_summary(value) -> bool:
    return isinstance(value, dict) and len(value) <= MAX_METRICS and all(
        isinstance(k, str) and JOB_FIELD_RX.fullmatch(k) and (
            type(v) is bool or (isinstance(v, str) and JOB_LABEL_RX.fullmatch(v))
            or (type(v) in (int, float) and -MAX_METRIC_VALUE <= v <= MAX_METRIC_VALUE and math.isfinite(v)))
        for k, v in value.items())


DATA_FIELDS["run.launched"] = {**DATA_FIELDS["run.launched"], "job": M("check", _job_launch)}
DATA_FIELDS["launch.ended"] = {**DATA_FIELDS["launch.ended"], "job_summary": M("check", _job_summary),
                               "job_summary_state": M("enum", JOB_SUMMARY_STATE)}
DATA_FIELDS["launch.requested"] = {**DATA_FIELDS["launch.requested"], "job_params": M("check", _job_params)}
ENVELOPE["source"]["kind"] = M("enum", SOURCE_KINDS, True)
ENVELOPE["source"]["auth"] = M("enum", AUTH, True)
ENVELOPE["agent"]["kind"] = M("enum", AGENT_KINDS, True)
ENVELOPE["link"] = M("enum", LINK)
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)

# --- stage 5.1 C2: the collector restart's result (docs/v5-stage5-1-plan.md section 3.4) ---------------------------------------
# job.result: what the restart helper wrote, as the next collector read it: the restart job's launch id, one fixed word
# (RESTART_WORD; "unreadable" when the file was not exactly a word and a number) and the whole seconds it took (absent when
# unreadable). On the restart run (agent kind script), launch-keyed. No text, no path, no value from outside the fixed set.
RESTART_WORD = frozenset({"ok", "still running", "task failed", "no health", "refused", "unreadable"})  # C2b: refused
JOB_RESULT_TYPES = ("job.result",)
LAUNCH_TYPES = LAUNCH_TYPES + JOB_RESULT_TYPES  # (launch-keyed: the API feeds it to the launch state)
EVENT_TYPES = EVENT_TYPES + JOB_RESULT_TYPES
DATA_FIELDS["job.result"] = {"launch_id": M("rx", UUID_RX, True), "word": M("enum", RESTART_WORD, True),
                             "seconds": M("int", (0, 3600))}
NATIVE_KEY["job.result"] = "launch:<launch_id>:result (one per restart launch)"
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)


# --- stage 5.1 C5b: the loop runner's events (docs/briefs/s5-c5b-runner-wiring.md item 9; C5a's fixed lists) ---------------
# All on the loop's own run (agent kind script, source launcher, auth internal): numbers and fixed labels only, at every
# privacy level. loop.started / loop.stopped frame a run; harness.proposed / .accepted / .rejected gain the runner's version
# numbers, `by`, `gate` and `reason` (C5a's fixed vocabularies, copied here: schema imports no runner; a test checks they
# equal core/agents/loop_runner.py's); loop.card says a promotion card's state (the server counts waiting cards from it).
# A harness event needs `version` (the loop runner) or `harness_version` (the ingest client): a cross-field check.
# Link "loop": a Claude session a loop started (its proposer, an eval's model call), filed under the loop's run by the
# MC_LOOP_RUN marker (hook_ingest); never top level, so never Your turn, attention, the badge or a toast.
LOOP_STOP_REASONS = frozenset({"iterations", "plateau", "cost_cap", "wall", "user", "crashes",
                               "unseen_used_up"})  # 5.2 FX1: the pin's unseen looks reached the hard cap
LOOP_GATES = frozenset({"scope", "tamper", "repeat", "budget", "rung", "hard_checks", "noise_floor", "paired",
                        "item_check", "check_score", "best_of", "user",  # RG: paired (repeats > 1 only)
                        "repeat_kind",  # 5.2 D2: the new skip rule (its reason label is its name)
                        "cost_quality", "slice_guard"})  # 5.2 D5: the cost and quality rule, the slice guard
LOOP_REASONS = frozenset({"passed", "outside_harness", "claude_settings", "link_or_submodule", "harness_export_refused",
                          "grader_changed", "too_many_files", "library_full", "file_too_long", "too_long",
                          "line_too_long", "add_only", "patch_too_big", "failed_check", "not_better_on_check",
                          "within_noise", "not_better", "could_not_judge", "broke_items", "not_picked", "turned_down",
                          "all_ties", "too_few_changed", "not_on_enough_items",  # RG: the paired gate's own
                          "cost_bar", "slice_worse",  # 5.2 D5: costlier and not past the larger bar; a slice worse
                          *LOOP_GATES})
LOOP_BY = frozenset({"gate", "user"})
LOOP_CARD_STATUS = frozenset({"pending", "superseded", "approved", "rejected"})
LOOP_TYPES = ("loop.started", "loop.stopped", "loop.card")
LINK = LINK | {"loop"}
EVENT_TYPES = EVENT_TYPES + LOOP_TYPES
VERSION_NUMBER = (1, 999_999)
DATA_FIELDS["loop.started"] = {"version": M("int", VERSION_NUMBER, True), "iterations": M("int", (1, 50), True),
                               "best_of": M("int", (1, 3), True), "cost_cap_usd": M("num", (0, 1000), True)}
DATA_FIELDS["loop.stopped"] = {"reason": M("enum", LOOP_STOP_REASONS, True)}
DATA_FIELDS["loop.card"] = {"card": M("int", (1, 10 ** 7), True), "version": M("int", VERSION_NUMBER, True),
                            "status": M("enum", LOOP_CARD_STATUS, True)}
for _t in HARNESS_TYPES:
    DATA_FIELDS[_t] = {**DATA_FIELDS[_t], "harness_version": M("rx", SHA256_HEX_RX),
                       "version": M("int", VERSION_NUMBER), "parent": M("int", VERSION_NUMBER),
                       "iteration": M("int", (0, 1000)), "commit": M("rx", COMMIT_RX), "tree_hash": M("rx", SHA256_HEX_RX),
                       "by": M("enum", LOOP_BY), "gate": M("enum", LOOP_GATES), "reason": M("enum", LOOP_REASONS)}


def _harness_cross(data: dict) -> None:
    """C5b: a harness event names its version: the runner's number, or the ingest client's harness hash."""
    if data.get("version") is None and data.get("harness_version") is None:
        raise SchemaError("data.version", "missing (a harness event needs version or harness_version)")


for _t in HARNESS_TYPES:
    CROSS_CHECKS[_t] = _harness_cross
    NATIVE_KEY[_t] = NATIVE_KEY[_t] + f"; loop:<run_id>:{_t}:<version>[:<by>] (the loop runner: one per version)"
NATIVE_KEY["loop.started"] = "loop:<run_id>:started (one per loop run)"
NATIVE_KEY["loop.stopped"] = "loop:<run_id>:stopped (one per loop run)"
NATIVE_KEY["loop.card"] = "loop:<run_id>:card:<n>:<status> (one per card and state)"
NATIVE_KEY["eval.score"] = NATIVE_KEY["eval.score"] + ("; loop:<run_id>:score:<work key> and loop:<run_id>:score:<work "
                                                       "key>:item:<i> (a loop's eval and its items)")
ENVELOPE["link"] = M("enum", LINK)
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)

# --- stage 5.2 BG: background work (docs/briefs/s5-2-background-work.md) ----------------------------------------------------
# bg.started / bg.ended: a background command (a Bash or PowerShell call run in the background) or a background agent a
# run started, and its end (the completion notice, a stop, or a start that failed). FIXED LABELS AND TIMES ONLY: the
# command is classified inside the transcript adapter into `label` and dropped there; its text, output, description and
# ids are never stored. `item` pairs a start with its end: the cursor key's HMAC of the call's tool_use_id (opaque, never
# the id itself). The label "agent" is a background agent (no prompt, no description). Readers (projections) give an idle
# run with open items the sub-state "background" (tests | other).
BG_LABEL = frozenset({"tests", "other", "agent"})
BG_TYPES = ("bg.started", "bg.ended")
EVENT_TYPES = EVENT_TYPES + BG_TYPES
# (5.2 ETA fix round) `scope` on a test item: "suite" or "focused" (the command named a test file, a node id or -k),
# classified in the adapter like the label and dropped there; an older event without it counts as "suite". `how` on an
# end: "notice" (the completion notice, any status), "stop" (KillShell / KillBash / TaskStop) or "error" (a start that
# never ran); an older end without it counts as before. Fixed enums only.
BG_SCOPE = frozenset({"suite", "focused"})
# (5.2 SL) `where` on a test item: the trusted checkout it ran in, "main" or "wt-<12 hex>" (test_scope.checkout_where:
# a fixed word and a digest of a side-session worktree's folded name; never a path)
WHERE_RX = test_scope.WHERE_RX
BG_HOW = frozenset({"notice", "stop", "error"})
DATA_FIELDS["bg.started"] = {"item": MID(True), "label": M("enum", BG_LABEL, True), "scope": M("enum", BG_SCOPE), "where": M("rx", WHERE_RX), "untimed": M("bool")}
# (5.2 BW) `wait` on a wake-up (ScheduleWakeup) or a monitor (Monitor) item, labelled "other", and `limit_s`, its own
# time limit in whole seconds (the wake-up's delay, the monitor's timeout), read from the call's input as a number only:
# the view closes the item by itself after it. Never the prompt, reason, command or description
BG_WAIT = frozenset({"wakeup", "monitor"})
DATA_FIELDS["bg.started"]["wait"] = M("enum", BG_WAIT)
DATA_FIELDS["bg.started"]["limit_s"] = M("int", (0, 6 * 3600))
# (fix round 3) `agent_run`: on a background agent's end, the subagent's own run id (a uuid5 of kind, session and agent
# id, the run_id its own events already carry): its items close with it (a stopped subagent's shells go with it)
DATA_FIELDS["bg.ended"] = {"item": MID(True), "label": M("enum", BG_LABEL), "agent_run": M("rx", UUID_RX),
                           "how": M("enum", BG_HOW)}
NATIVE_KEY["bg.started"] = "the item (the cursor key's HMAC of the background call's tool_use_id): one per call"
NATIVE_KEY["bg.ended"] = "the item: one end per call (the first one stored wins: a notice, a stop, a failed start)"
# (5.2 FN, docs/briefs/s5-2-finished-notice.md) bg.notice: EACH completion notice of a background agent (the first and
# every later one: a helper resumed by SendMessage notifies again), on the parent's run, beside the item's one bg.ended.
# `state` is a fixed enum read from the harness's own summary wording only: "finished" (it stopped with no background
# work of its own still running) or "waiting" (it is waiting on its own background work). `agent_run` names the
# helper's run. Never the notice's text, description or ids. Readers (projections) close the helper's items begun by a
# "finished" notice at that notice; "waiting" closes nothing.
NOTICE_STATE = frozenset({"finished", "waiting"})
EVENT_TYPES = EVENT_TYPES + ("bg.notice",)
DATA_FIELDS["bg.notice"] = {"item": MID(True), "agent_run": M("rx", UUID_RX, True), "state": M("enum", NOTICE_STATE, True)}
NATIVE_KEY["bg.notice"] = "<item>:notice:<the notice record's ts> (one per notice; a delivered copy of a queued one adds none)"
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)

# --- stage 5.2 TL: the end-of-turn label (docs/briefs/s5-2-turn-label.md) --------------------------------------------------
# turn.labeled: the label an agent gave the turn it is ending (tools/turn_label.py, through the hooks' ingest route, so it
# is a claim like any hook event): "needs_you" (a real question or approval), "your_turn" (done; look when convenient) or
# "continuing" (it carries on by itself). A FIXED ENUM ONLY: no text of any kind (plan section 11). Readers
# (projections.label_of) apply it to the turn end that follows it, until a new turn begins.
# 5.2 SY (docs/briefs/s5-2-side-session-turn.md): + "done" (my work is finished and my result has gone to my planner).
TURN_LABEL = frozenset({"needs_you", "your_turn", "continuing", "done"})
EVENT_TYPES = EVENT_TYPES + ("turn.labeled",)
DATA_FIELDS["turn.labeled"] = {"label": M("enum", TURN_LABEL, True)}
NATIVE_KEY["turn.labeled"] = "run_id:hook:TurnLabel:receive ts (the collector's clock, as turn.prompted)"
ENVELOPE["type"] = M("enum", frozenset(EVENT_TYPES), True)


def tags_table() -> dict[str, dict[str, str]]:
    """{event type: {field: tag}} for tests and docs: the tags as data."""
    return {t: {name: f.tag for name, f in fields.items()} for t, fields in DATA_FIELDS.items()}


def c_fields(event_type: str) -> frozenset:
    return frozenset(n for n, f in DATA_FIELDS[event_type].items() if f.tag == "C")


# --- validation ------------------------------------------------------------------------------------------------------
def _check_value(f: Field, value, path: str) -> None:
    kind = f.kind
    if kind == "any":
        return
    if kind == "enum":
        if not isinstance(value, str) or value not in f.arg:
            raise SchemaError(path, "not in its enum")
    elif kind == "rx":
        if not isinstance(value, str) or not f.arg.fullmatch(value):
            raise SchemaError(path, "does not match its pattern")
    elif kind == "enum_hash":  # a value from a closed list, or its salted hash
        if not isinstance(value, str) or (value not in f.arg and not HASH_RX.fullmatch(value)):
            raise SchemaError(path, "neither a known value nor a hash")
    elif kind == "hash":
        if not isinstance(value, str) or not HASH_RX.fullmatch(value):
            raise SchemaError(path, "an identifying value must be in reduced form (hash or label)")
    elif kind == "int":
        lo, hi = f.arg
        if type(value) is not int or not lo <= value <= hi:
            raise SchemaError(path, "not an integer in range")
    elif kind == "num":
        lo, hi = f.arg
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi \
                or not math.isfinite(value):  # (b9b B5: range first; isfinite raises OverflowError on a huge int)
            raise SchemaError(path, "not a number in range")
    elif kind == "bool":
        if type(value) is not bool:
            raise SchemaError(path, "not a boolean")
    elif kind == "ts":
        if not isinstance(value, str) or not TS_RX.fullmatch(value):
            raise SchemaError(path, "not a normalised UTC timestamp")
    elif kind == "list_enum":
        if not isinstance(value, list) or len(value) > 8 or any(not isinstance(v, str) or v not in f.arg for v in value):
            raise SchemaError(path, "not a list of enum values")
    elif kind == "days":
        ok = isinstance(value, list) and len(value) <= MAX_DAYS
        for row in value if ok else ():
            ok = ok and isinstance(row, list) and len(row) == 5 and isinstance(row[0], str) and DAY_RX.fullmatch(row[0]) \
                and all(type(n) is int and 0 <= n <= MAX_COUNT for n in row[1:])
        if not ok:
            raise SchemaError(path, "not a valid day list")
    elif kind == "check":  # B7: a small structure validated by its function
        if not f.arg(value):
            raise SchemaError(path, "does not pass its check")
    else:  # pragma: no cover - a table typo
        raise SchemaError(path, "unknown field kind")


def _check_object(spec: dict, obj, path: str, allowed_c: frozenset) -> None:
    if not isinstance(obj, dict):
        raise SchemaError(path, "not an object")
    for key in obj:
        if key not in spec:
            raise SchemaError(path, "unknown field")  # never echo the name: it may come from outside
        f = spec[key]
        if not isinstance(f, dict) and f.tag == "C" and obj[key] is not None and key not in allowed_c:
            raise SchemaError(f"{path}.{key}" if path else key, "content field without content_level opt-in")
    for key, f in spec.items():
        present = key in obj and obj[key] is not None
        sub = f"{path}.{key}" if path else key
        if isinstance(f, dict):
            if key not in obj or obj[key] is None:
                raise SchemaError(sub, "missing")
            _check_object(f, obj[key], sub, allowed_c)
            continue
        if not present:
            if f.required:
                raise SchemaError(sub, "missing")
            continue
        _check_value(f, obj[key], sub)


def validate_event(event: dict) -> None:
    """Raise SchemaError unless the event obeys schema v1 and its tags."""
    if not isinstance(event, dict):
        raise SchemaError("", "not an object")
    etype = event.get("type")
    if not isinstance(etype, str) or etype not in DATA_FIELDS:
        raise SchemaError("type", "not an event type")
    level = event.get("content_level")
    if not isinstance(level, str) or not CONTENT_LEVEL_RX.fullmatch(level):
        raise SchemaError("content_level", "invalid")
    allowed_c = frozenset() if level == "none" else frozenset(level[len("opt-in:"):].split(","))
    if allowed_c - c_fields(etype):
        raise SchemaError("content_level", "names a field that is not a content field of this type")
    if "data" not in event:
        raise SchemaError("data", "missing")
    _check_object(ENVELOPE, {k: v for k, v in event.items() if k != "data"}, "", allowed_c)
    _check_object(DATA_FIELDS[etype], event["data"], "data", allowed_c)
    cross = CROSS_CHECKS.get(etype)  # B8b
    if cross is not None:
        cross(event["data"])


# --- ids -------------------------------------------------------------------------------------------------------------
def _part(value, what: str) -> str:
    if not isinstance(value, str) or not value or "\x1f" in value:
        raise SchemaError(what, "missing or invalid native key")
    return value


def make_event_id(agent_kind: str, event_type: str, native_key) -> str:
    """UUIDv5 of (agent kind, event type, native key). An event with no native key cannot be built."""
    if event_type not in NATIVE_KEY:
        raise SchemaError("type", "not an event type")
    return str(uuid.uuid5(NAMESPACE, "\x1f".join((_part(agent_kind, "agent"), event_type, _part(native_key, "native_key")))))


def make_run_id(kind: str, session_id: str, agent_id: str | None = None) -> str:
    """(kind, sessionId), or (kind, sessionId, agentId) for a subagent."""
    parts = [_part(kind, "agent"), "run", _part(session_id, "session")]
    if agent_id is not None:
        parts.append(_part(agent_id, "agent_id"))
    return str(uuid.uuid5(NAMESPACE, "\x1f".join(parts)))


def build_event(event_type: str, *, agent_kind: str, native_key, ts: str, observed_ts: str, run_id: str,
                data: dict, source_kind: str, adapter_version: str, native_id=None, attribution="record", parent_run_id=None, root_run_id=None, link=None,
                retry_of_run_id=None, cursor=None, auth="file-watch", agent_version=None, entrypoint=None,
                redaction_version="1", hits=0, content_level="none") -> dict:
    """Assemble and validate one event. Raises SchemaError (no native key, a C field, a raw M_ID...)."""
    event = {
        "schema": SCHEMA_VERSION,
        "event_id": make_event_id(agent_kind, event_type, native_key),
        "source": {"kind": source_kind, "adapter_version": adapter_version, "cursor": cursor,
                   "native_id": native_key if native_id is None else native_id, "auth": auth},
        "ts": ts, "observed_ts": observed_ts,
        "agent": {"kind": agent_kind, "version": agent_version, "entrypoint": entrypoint},
        "attribution": attribution, "run_id": run_id, "parent_run_id": parent_run_id,
        "root_run_id": root_run_id or run_id, "link": link,
        "retry_of_run_id": retry_of_run_id, "type": event_type, "data": data, "content_level": content_level,
        "redaction": {"version": redaction_version, "hits": hits},
    }
    validate_event(event)
    return event


# --- ULID (written here: no dependency) -------------------------------------------------------------------------------
_CROCKFORD = "0123456789ABCDEF" "GHJKMNPQRSTVWXYZ"
_ulid_lock = threading.Lock()
_ulid_last = (0, 0)


def new_ulid(now_ms: int | None = None, entropy=secrets.token_bytes) -> str:
    """26 characters, sortable by creation time; strictly increasing within this process even in one millisecond."""
    global _ulid_last
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    with _ulid_lock:
        last_ms, last_rand = _ulid_last
        rand = int.from_bytes(entropy(10), "big")
        if ms <= last_ms:  # same millisecond (or a clock step back): count up so ordering never goes backwards
            ms, rand = last_ms, last_rand + 1
            if rand >= 1 << 80:
                ms, rand = ms + 1, 0
        _ulid_last = (ms, rand)
    value = (ms << 80) | rand
    return "".join(_CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5))
