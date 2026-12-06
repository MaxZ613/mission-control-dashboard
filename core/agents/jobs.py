"""Stage 5.1 C1a: saved jobs (docs/v5-stage5-1-plan.md section 3; brief docs/briefs/s5-c1a-jobs.md).

The pure parts of the launcher's job path: the job template (`pipeline-templates/jobs/<id>.json`, `"kind": "job"`, read
from the committed template ref like every template), its typed params, the job-only argument rule, the computed
timeouts, the two environment classes, the code export at the ref, the two new output parsers and the app-port lookup.
The flow (prepare, the Hello summary, start, the per-command driver, the end) is the launcher's, on the stage-end checks'
script path.

What a job may and may not do:
  * Typed params only: int (min, max, default), choice (a fixed list of labels), bool, and the filled-in kinds the
    collector computes: app_port (the app's own port, found from the app's signed prepare request and checked with a
    signed health answer) and commit (a commit of the launch repo, picked from a list). `{out_file}` is a built-in
    placeholder: a path in the job's private folder. No free text, ever.
  * Arguments: a token is a literal (stage_checks' rules, no braces), a placeholder alone, or one prefix from
    ARG_PREFIXES followed by one placeholder. The stage-end checks keep their stricter rule (stage_checks.check_arg).
  * The code that runs is an export of the dashboard at the template ref (each listed blob written from `git cat-file
    --batch`, checked against its blob id, read-only), into a private folder under the collector's folder, deleted at
    the end (review H3), so no attribute, filter or symlink can change what runs. Only `where: {"worktree": <commit param>}` (a sandbox job)
    runs in a fresh worktree at a picked commit instead (the full test run).
  * Environments: `sandbox` (the stage-end checks' allowlist, a temp home) or `real` (the same allowlist with the user's
    real USERPROFILE, LOCALAPPDATA and APPDATA, so it can read the app secret). `real` only for the dashboard's own job
    templates, always from the export.
  * Output: exit codes, the counts parsers of the checks, and `json_summary`: an allowlist of numbers, booleans and fixed
    labels per job read from the job's own summary file, which is then deleted. Never a byte of output text.

The export helper (list_tree, export_tree) is meant to be shared with the loop runner's frozen-grader export (C4): it
takes the paths to export as an argument.
"""

from __future__ import annotations

import hashlib
import json
import math
import ntpath
import os
import re
import shutil
import socket
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import stage_checks

JOB_KIND = "job"
JOBS_DIR = "pipeline-templates/jobs"
JOB_KEYS = frozenset({"id", "kind", "title", "env", "params", "commands"})
JOB_OPTIONAL = frozenset({"where", "special", "about"})  # wi-i2: about (one sentence, stage_checks.check_about)
# C2 (plan 3.4): a job the launcher runs itself, with no commands and no params of its own. The only one: the collector
# restart (a real-env dashboard job; core/agents/restart_helper.py does the work after the collector has gone).
SPECIAL_RESTART = "collector-restart"
SPECIALS = (SPECIAL_RESTART,)
ENVS = ("sandbox", "real")
PARAM_TYPES = ("int", "choice", "bool", "app_port", "commit")
FILLED_TYPES = ("app_port",)  # computed by the collector, never sent by the dialog or an agent
PARAM_KEYS = {"int": frozenset({"type", "min", "max", "default"}), "choice": frozenset({"type", "choices", "default"}),
              "bool": frozenset({"type", "default"}), "app_port": frozenset({"type"}), "commit": frozenset({"type"})}
BUILTINS = {"out_file": ("sandbox", "real")}  # the filled-in placeholder no template declares
COMMAND_KEYS = frozenset({"name", "argv", "cwd", "timeout_s", "timeout", "check"})
COMMAND_REQUIRED = frozenset({"name", "argv", "cwd"})
TIMEOUT_KEYS = frozenset({"per", "factor_s", "plus_s"})
CHECK_KINDS = (*stage_checks.CHECK_KINDS, "exit", "json_summary")
ARG_PREFIXES = ("http://127.0.0.1:",)  # the only literal a placeholder may follow in one token
PARAM_NAME_RX = re.compile(r"[a-z][a-z_]{0,31}")
PLACEHOLDER_RX = re.compile(r"\{([a-z][a-z_]{0,31})\}")
LABEL_RX = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
TITLE_RX = re.compile(r"[A-Za-z0-9 _.,()'-]{1,60}")
COMMIT_RX = re.compile(r"[0-9a-f]{40}")
MAX_PARAMS = 8
MAX_CHOICES = 16
INT_MIN, INT_MAX = 0, 1_000_000
MAX_FACTOR_S = 3600
MAX_COMMITS = 30  # the commit picker's list: HEAD's last commits and the local branch tips (each capped)

# The json_summary allowlist per job: {field: (paths, kind)}; a field's value is the value at its one path, or the sum of
# its paths (ints and numbers only). Kinds: "int" (0..10**12), "number" (finite, +-10**12), "bool", ("label", labels).
# A job whose template asks for json_summary must have an entry here (a template edit can never widen what is read).
SOAK_ANSWERS = ("health", "live", "attention", "usage")
SUMMARY_FIELDS: dict[str, dict] = {
    "soak": {
        "passed": ((("passed",),), "bool"),
        "minutes": ((("minutes",),), "number"),
        "ticks": ((("ticks",),), "int"),
        "missed_ticks": ((("missed_ticks",),), "int"),
        "answers_ok": (tuple(("answers", a, "ok") for a in SOAK_ANSWERS), "int"),
        "answers_total": (tuple(("answers", a, s) for a in SOAK_ANSWERS
                                for s in ("ok", "error", "unverified", "down")), "int"),
        "ram_mb_max": ((("collector", "ram_mb", "max"),), "number"),
        "ram_mb_budget": ((("collector", "ram_mb", "budget"),), "number"),
        "collector_restarts": ((("collector", "restarts"),), "int"),
        "every_answer_verified_and_ok": ((("checks", "every_answer_verified_and_ok"),), "bool"),
        "collector_answered_every_tick": ((("checks", "collector_answered_every_tick"),), "bool"),
        "ram_under_budget": ((("checks", "ram_under_budget"),), "bool"),
    },
}
SUMMARY_MAX = 10 ** 12
MAX_SUMMARY_BYTES = 256 * 1024

# the code export (review H3): the paths of the dashboard a job's code needs, with caps
EXPORT_PATHS = ("core", "tools", "server.py")
MAX_EXPORT_FILES = 2000
MAX_EXPORT_BYTES = 64 * 1024 * 1024
EXPORT_MODES = ("100644", "100755")
SEGMENT_RX = re.compile(r"[A-Za-z0-9_.@+-][A-Za-z0-9_.@+ -]{0,99}")  # ("." and ".." end in a dot: refused below)
RESERVED_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))})
REFUSED_ATTRIBUTES = frozenset({"filter", "ident", "working-tree-encoding"})  # and every export-* attribute
JOB_DIR_PREFIX = "job-"  # <launch folder>/job-<launch id>/: code/, home/, temp/, local/, roaming/, out/

# the environments (plan 3.2): the checks' allowlist without the dev-server ports; `real` changes four values
ENV_KEYS = stage_checks.ENV_KEYS - {"VITE_PORT", "DEMO_PORT"}
REAL_VARS = ("USERPROFILE", "LOCALAPPDATA", "APPDATA")


class JobError(Exception):
    """A refusal with one fixed sentence (never a value from outside)."""

    def __init__(self, error: str, message: str):
        super().__init__(message)
        self.error, self.message = error, message


# --- the template ------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Param:
    name: str
    type: str
    min: int | None = None
    max: int | None = None
    default: object = None
    choices: tuple = ()

    def view(self) -> dict:
        """The dialog's view of this param (no value is filled in here)."""
        out: dict = {"name": self.name, "type": self.type}
        if self.type == "int":
            out.update(min=self.min, max=self.max, default=self.default)
        elif self.type == "choice":
            out.update(choices=list(self.choices), default=self.default)
        elif self.type == "bool":
            out["default"] = self.default
        return out


@dataclass(frozen=True)
class Timeout:
    fixed: int | None = None
    per: str | None = None
    factor_s: int = 0
    plus_s: int = 0

    def seconds(self, values: Mapping) -> int:
        return self.fixed if self.fixed is not None else values[self.per] * self.factor_s + self.plus_s

    def words(self) -> str:
        return f"{self.fixed} s" if self.fixed is not None else f"{self.per} x {self.factor_s} s + {self.plus_s} s"


@dataclass(frozen=True)
class JobCommand:
    name: str
    check: str | None  # a parser (CHECK_KINDS) or None for a setup step (a failed one skips the rest)
    argv: tuple  # symbolic: argv[0] is a stage_checks.TOOLS name, the rest literals, placeholders or prefix+placeholder
    cwd: str
    timeout: Timeout


@dataclass(frozen=True)
class JobTemplate:
    id: str
    title: str
    env: str
    params: tuple  # Param, in the template's order
    commands: tuple
    where: str | None  # the commit param a fresh worktree is made at (None: the code export at the ref)
    version: str
    kind: str = JOB_KIND
    models: tuple = ()
    report_path: None = None
    special: str | None = None  # C2: SPECIAL_RESTART (no commands, no params: the launcher's own path)
    about: str | None = None  # wi-i2: the summary's About line, right after the title line (None: no line)

    @property
    def may_run_commands(self) -> bool:
        return True

    def param(self, name: str) -> Param | None:
        return next((p for p in self.params if p.name == name), None)

    @property
    def chosen(self) -> tuple:
        """The params the dialog or an agent gives (everything but the filled-in kinds)."""
        return tuple(p for p in self.params if p.type not in FILLED_TYPES)

    def placeholders(self) -> set:
        return {m for c in self.commands for a in c.argv[1:] for m in PLACEHOLDER_RX.findall(a)}


def _int(value, lo: int, hi: int) -> bool:
    return type(value) is int and lo <= value <= hi


def check_job_arg(arg, names: set) -> bool:
    """A job argument: a literal under stage_checks' rules (no brace at all), a placeholder alone, or one ARG_PREFIXES
    literal followed by one placeholder; a placeholder must be in `names`."""
    if not isinstance(arg, str) or len(arg) > 80 or stage_checks.refused_arg(arg):
        return False
    for prefix in ("", *ARG_PREFIXES):
        if arg.startswith(prefix):
            m = PLACEHOLDER_RX.fullmatch(arg[len(prefix):])
            if m is not None:
                return m.group(1) in names
    return "{" not in arg and "}" not in arg and stage_checks.check_arg(arg)


def _parse_param(name, spec, refuse) -> Param:
    if not isinstance(name, str) or not PARAM_NAME_RX.fullmatch(name) or name in BUILTINS:
        raise refuse("A param's name is not a short lowercase word, or is a filled-in name.")
    if not isinstance(spec, dict) or spec.get("type") not in PARAM_TYPES or set(spec) != PARAM_KEYS[spec["type"]]:
        raise refuse("A param is not one of int, choice, bool, app_port or commit with exactly its keys.")
    kind = spec["type"]
    if kind == "int":
        lo, hi, default = spec["min"], spec["max"], spec["default"]
        if not (_int(lo, INT_MIN, INT_MAX) and _int(hi, INT_MIN, INT_MAX) and _int(default, INT_MIN, INT_MAX)
                and lo <= default <= hi):
            raise refuse("An int param's min, max and default are not whole numbers with min <= default <= max.")
        return Param(name, kind, lo, hi, default)
    if kind == "choice":
        choices, default = spec["choices"], spec["default"]
        if not isinstance(choices, list) or not 1 <= len(choices) <= MAX_CHOICES or len(set(map(str, choices))) \
                != len(choices) or not all(isinstance(c, str) and LABEL_RX.fullmatch(c) and stage_checks.check_arg(c) for c in choices) \
                or default not in choices:
            raise refuse("A choice param is not a list of up to 16 distinct labels with its default among them.")
        return Param(name, kind, default=default, choices=tuple(choices))
    if kind == "bool":
        if type(spec["default"]) is not bool:
            raise refuse("A bool param's default is not true or false.")
        return Param(name, kind, default=spec["default"])
    return Param(name, kind)


def _parse_timeout(item: dict, params: dict, refuse) -> Timeout:
    lo, hi = stage_checks.MIN_TIMEOUT_S, stage_checks.MAX_TIMEOUT_S
    if ("timeout_s" in item) == ("timeout" in item):
        raise refuse("A command has neither or both of timeout_s and timeout.")
    if "timeout_s" in item:
        if not _int(item["timeout_s"], lo, hi):
            raise refuse("A command's timeout_s is not a number of seconds from 10 to 7200.")
        return Timeout(fixed=item["timeout_s"])
    spec = item["timeout"]
    if not isinstance(spec, dict) or set(spec) != TIMEOUT_KEYS:
        raise refuse("A computed timeout is not {per, factor_s, plus_s}.")
    per = params.get(spec["per"]) if isinstance(spec["per"], str) else None
    if per is None or per.type != "int" or not _int(spec["factor_s"], 1, MAX_FACTOR_S) \
            or not _int(spec["plus_s"], 0, hi):
        raise refuse("A computed timeout is not an int param times 1 to 3600 s plus 0 to 7200 s.")
    timeout = Timeout(per=per.name, factor_s=spec["factor_s"], plus_s=spec["plus_s"])
    if not (lo <= timeout.seconds({per.name: per.min}) and timeout.seconds({per.name: per.max}) <= hi):
        raise refuse("A computed timeout can fall outside 10 to 7200 s for its param's range.")
    return timeout


def parse_job_template(doc, raw: bytes, expect_id: str, refuse: Callable[[str], Exception], *,
                       own: bool) -> JobTemplate:
    """The job template's strict shape (plan 3.1). `own`: read from the dashboard's own pipeline-templates/jobs/ at the
    template ref (anything else is refused: a job, and above all a `real` one, is the dashboard's own). `refuse(message)`
    makes the launcher's TemplateError."""
    if not own:
        raise refuse("A job lives only in the dashboard's pipeline-templates/jobs/.")
    if not isinstance(doc, dict) or set(doc) - JOB_KEYS - JOB_OPTIONAL or not JOB_KEYS <= set(doc) \
            or doc["kind"] != JOB_KIND:
        raise refuse("The job's keys are not id, kind, title, env, params, commands and an optional where, special and "
                     "about.")
    if not isinstance(doc["id"], str) or doc["id"] != expect_id or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", expect_id):
        raise refuse("The job's id does not match its file.")
    if not isinstance(doc["title"], str) or not TITLE_RX.fullmatch(doc["title"]):
        raise refuse("The job's title is not plain text.")
    about = doc.get("about")
    if "about" in doc and not stage_checks.check_about(about):
        raise refuse(f"The job's about is not {stage_checks.ABOUT_RULE}.")
    env = doc["env"]
    if env not in ENVS:
        raise refuse("The job's env is not sandbox or real.")
    if "special" in doc:  # C2: the launcher's own job (the collector restart): nothing of its own to run
        if doc["special"] not in SPECIALS:
            raise refuse("The job's special kind is not one the launcher knows.")
        if env != "real" or doc["params"] != {} or doc["commands"] != [] or "where" in doc:
            raise refuse("A special job is a real-env job with no params, no commands and no where.")
        return JobTemplate(expect_id, doc["title"], env, (), (), None, hashlib.sha256(raw).hexdigest(),
                           special=doc["special"], about=about)
    raw_params = doc["params"]
    if not isinstance(raw_params, dict) or len(raw_params) > MAX_PARAMS:
        raise refuse("The job's params are not an object of up to 8 params.")
    params = {name: _parse_param(name, spec, refuse) for name, spec in raw_params.items()}
    for kind in ("app_port", "commit"):
        if sum(p.type == kind for p in params.values()) > 1:
            raise refuse("A job has at most one app_port and one commit param.")
    where = None
    if "where" in doc:
        spec = doc["where"]
        target = params.get(spec.get("worktree")) if isinstance(spec, dict) and set(spec) == {"worktree"} \
            and isinstance(spec.get("worktree"), str) else None
        if target is None or target.type != "commit":
            raise refuse("The job's where is not {worktree: <its commit param>}.")
        if env != "sandbox":
            raise refuse("A real job runs only from the export at the template ref, never in a worktree.")
        where = target.name
    if any(p.type == "commit" for p in params.values()) and where is None:
        raise refuse("A commit param is only for a job that runs in a fresh worktree at it (where).")
    names = set(params) | {b for b, envs in BUILTINS.items() if env in envs}
    items = doc["commands"]
    if not isinstance(items, list) or not 1 <= len(items) <= stage_checks.MAX_COMMANDS:
        raise refuse("The job's commands are not a list of 1 to 8 commands.")
    commands, seen = [], set()
    for item in items:
        if not isinstance(item, dict) or set(item) - COMMAND_KEYS or not COMMAND_REQUIRED <= set(item):
            raise refuse("A command is not {name, argv, cwd, timeout_s or timeout, check}.")
        name, argv, cwd, check = item["name"], item["argv"], item["cwd"], item.get("check")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) or name in seen:
            raise refuse("A command's name is not a unique short word.")
        if not isinstance(argv, list) or not 1 <= len(argv) <= stage_checks.MAX_ARGS \
                or argv[0] not in stage_checks.TOOLS or not all(check_job_arg(a, names) for a in argv[1:]):
            raise refuse("A command's argv is not an allowed tool with plain arguments and typed placeholders.")
        if cwd not in stage_checks.CWDS:
            raise refuse("A command's cwd is not . or frontend.")
        timeout = _parse_timeout(item, params, refuse)
        if check is not None and check not in CHECK_KINDS:
            raise refuse("A command's check is not pytest, verify, e2e, exit or json_summary.")
        if check == "json_summary" and ("{out_file}" not in argv[1:] or expect_id not in SUMMARY_FIELDS):
            raise refuse("A json_summary command must pass {out_file}, and the job must have a summary allowlist.")
        seen.add(name)
        commands.append(JobCommand(name, check, tuple(argv), cwd, timeout))
    if not any(c.check for c in commands):
        raise refuse("The job runs no check.")
    used = {m for c in commands for a in c.argv[1:] for m in PLACEHOLDER_RX.findall(a)}
    used |= {c.timeout.per for c in commands if c.timeout.per} | ({where} if where else set())
    if set(params) - used:
        raise refuse("A param is never used.")
    return JobTemplate(expect_id, doc["title"], env, tuple(params.values()), tuple(commands), where,
                       hashlib.sha256(raw).hexdigest(), about=about)


# --- params ---------------------------------------------------------------------------------------------------------------
def validate_params(job: JobTemplate, given, commits: Callable[[], list]) -> dict:
    """The chosen params' typed values (a missing int, choice or bool takes its default; a commit must be given and in
    `commits()`). A filled-in kind, an unknown name or a value of the wrong type is refused."""
    if not isinstance(given, dict) or set(given) - {p.name for p in job.chosen}:
        raise JobError("invalid params", "The params do not match the job's params.")
    out: dict = {}
    for p in job.chosen:
        value = given.get(p.name, p.default)
        if p.type == "int" and not _int(value, p.min, p.max):
            raise JobError("invalid params", f"{p.name} is a whole number from {p.min} to {p.max}.")
        if p.type == "choice" and (not isinstance(value, str) or value not in p.choices):
            raise JobError("invalid params", f"{p.name} is not one of the job's choices.")
        if p.type == "bool" and type(value) is not bool:
            raise JobError("invalid params", f"{p.name} is true or false.")
        if p.type == "commit":
            if not isinstance(value, str) or not COMMIT_RX.fullmatch(value):
                raise JobError("invalid params", f"{p.name} is a commit from the list.")
            if value not in commits():
                raise JobError("invalid params", f"{p.name} is not one of the commits offered.")
        out[p.name] = value
    return out


def params_from_text(job: JobTemplate, texts) -> dict:
    """An agent's `--param k=v` strings as typed values (validate_params then checks them like the dialog's). Strict
    spellings only: digits, true/false, a listed label, a 40-hex commit."""
    if not isinstance(texts, dict) or len(texts) > MAX_PARAMS:
        raise JobError("invalid params", "The params are not name=value pairs.")
    out: dict = {}
    for name, text in texts.items():
        p = job.param(name) if isinstance(name, str) else None
        if p is None or p.type in FILLED_TYPES or not isinstance(text, str) or len(text) > 40:
            raise JobError("invalid params", "A param is not one of the job's.")
        if p.type == "int":
            if not re.fullmatch(r"[0-9]{1,7}", text):
                raise JobError("invalid params", "A param is not a whole number.")
            out[name] = int(text)
        elif p.type == "bool":
            if text not in ("true", "false"):
                raise JobError("invalid params", "A param is not true or false.")
            out[name] = text == "true"
        else:
            out[name] = text
    return out


def text_of(value) -> str:
    return ("true" if value else "false") if type(value) is bool else str(value)


def render_arg(arg: str, values: Mapping) -> str:
    return PLACEHOLDER_RX.sub(lambda m: text_of(values[m.group(1)]), arg)


def resolve_argv(command: JobCommand, tools: stage_checks.Toolchain, values: Mapping) -> list[str]:
    return [*tools.program(command.argv[0]), *(render_arg(a, values) for a in command.argv[1:])]


NODE_TOOLS = ("pnpm", "node")  # C2b: the programs that need the pnpm store and the Playwright browsers


def needs_node_tools(job: JobTemplate) -> bool:
    """C2b: whether the job's commands run pnpm or node, so its toolchain needs the pnpm store and the Playwright
    browsers (a python-only job, such as the soak or the full test run, needs neither). A job has no {pnpm_store}
    placeholder at all (it is not one of BUILTINS, and check_arg refuses braces), so no job can name a store it lacks."""
    return any(c.argv[0] in NODE_TOOLS for c in job.commands)


def timeouts(job: JobTemplate, values: Mapping) -> list[int]:
    return [c.timeout.seconds(values) for c in job.commands]


def wall_refusal(total: int, wall_s: int) -> JobError | None:
    """Plan 3.1 / review M2: the commands' timeouts plus the margin must fit the Hello-approved wall limit."""
    if total + stage_checks.WALL_MARGIN_S <= wall_s:
        return None
    return JobError("wall too short", f"The commands' timeouts ({total} s) plus {stage_checks.WALL_MARGIN_S} s are more "
                                      f"than the wall limit ({wall_s} s): raise the wall limit in Settings -> Launch & "
                                      f"approvals.")


def event_params(job: JobTemplate, values: Mapping) -> dict:
    """The typed values for events and the snapshot: numbers, booleans, labels and commits only (out_file and the
    dashboard path are never in it)."""
    return {p.name: values[p.name] for p in job.params if p.name in values}


# --- the commit picker -------------------------------------------------------------------------------------------------------
def commit_choices(git, repo: Path) -> list[str]:
    """The commits a commit param may name: HEAD's last MAX_COMMITS commits, then the MAX_COMMITS most recently committed
    local branch tips (fix round L2: by committer date, so a pile of old branches can't push recent tips off)."""
    found: list[str] = []
    for args in (["rev-list", f"--max-count={MAX_COMMITS}", "HEAD"],
                 ["for-each-ref", "--sort=-committerdate", f"--count={MAX_COMMITS}", "--format=%(objectname)",
                  "refs/heads/"]):
        done = git(repo, args)
        if done.code != 0:
            continue
        for line in done.out.decode("ascii", "replace").split():
            if COMMIT_RX.fullmatch(line) and line not in found:
                found.append(line)
    return found


# --- the environments (plan 3.2) ---------------------------------------------------------------------------------------------
def build_env(env_class: str, tools: stage_checks.Toolchain, temp: Path, real: Mapping | None = None) -> dict:
    """The child's environment, NEW: the checks' allowlist (no dev-server ports). `real` keeps that allowlist and points
    USERPROFILE (and HOME), LOCALAPPDATA and APPDATA at the user's real folders, from `real` (the collector's own
    environment); TEMP and TMP stay the job's own."""
    env = {k: v for k, v in stage_checks.build_env(tools, temp, 1).items() if k in ENV_KEYS}
    if env_class == "real":
        source = real if real is not None else os.environ
        for var in REAL_VARS:
            value = source.get(var)
            if not isinstance(value, str) or not ntpath.isabs(value) or "\0" in value or value.startswith("\\\\"):
                raise JobError("no profile", "The collector's profile folders are not set, so a real job can't run.")
            env[var] = value
        env["HOME"] = env["USERPROFILE"]
    elif env_class != "sandbox":
        raise JobError("template refused", "The job's env is not sandbox or real.")
    assert set(env) == (ENV_KEYS if tools.browsers else ENV_KEYS - {"PLAYWRIGHT_BROWSERS_PATH"})  # C2b
    return env


# --- the code export at the ref (review H3; C0 c) -----------------------------------------------------------------------------
@dataclass(frozen=True)
class Entry:
    mode: str
    sha: str
    size: int
    path: str


def safe_path(path: str) -> bool:
    """A tree path that extracts to exactly one ordinary file inside the export on Windows: plain segments only (no '.',
    '..', drive, backslash, colon, control character, trailing dot or space, reserved device name, .git)."""
    if not isinstance(path, str) or not 0 < len(path) <= 400:
        return False
    for seg in path.split("/"):
        low = seg.lower()
        if not SEGMENT_RX.fullmatch(seg) or seg.endswith((".", " ")) or low in (".git", ".claude") \
                or low.split(".", 1)[0] in RESERVED_NAMES:
            return False
    return True


def list_tree(git, repo: Path, commit: str, paths: tuple) -> list[Entry]:
    """The tree's entries under `paths` at `commit`, refused unless every one is a regular file (mode 100644 or 100755)
    at a safe path with no case twin, within the caps. Raises JobError("export refused", ...)."""
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise JobError("export refused", "The export's commit is not a commit.")
    done = git(repo, ["ls-tree", "-r", "-z", "-l", "--full-tree", commit, "--", *paths])
    if done.code != 0:  # SG: a repo whose own git settings run programs is refused with the runner's plain sentence
        raise JobError("export refused", getattr(done, "refusal", None) or "The export's tree could not be listed.")
    if len(done.out) >= 128 * 1024:  # GitRunner's read cap: a listing this long may be cut, so never trusted
        raise JobError("export refused", "The export's tree is too large to list.")
    entries, folded, total = [], set(), 0
    for item in done.out.split(b"\0"):
        if not item:
            continue
        meta, tab, name = item.partition(b"\t")
        parts = meta.split()
        try:
            path = name.decode("utf-8")
        except UnicodeDecodeError:
            raise JobError("export refused", "A file in the export has a name that is not UTF-8.") from None
        if not tab or len(parts) != 4:
            raise JobError("export refused", "The export's tree listing was not understood.")
        mode, kind, sha, size = (p.decode("ascii", "replace") for p in parts)
        if kind != "blob" or mode not in EXPORT_MODES:
            raise JobError("export refused", "The export holds something that is not a regular file (a link or a "
                                             "submodule).")
        if not safe_path(path) or path.casefold() in folded:
            raise JobError("export refused", "A file in the export has an unsafe path or a case twin.")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) or not size.isdigit():
            raise JobError("export refused", "The export's tree listing was not understood.")
        folded.add(path.casefold())
        total += int(size)
        entries.append(Entry(mode, sha, int(size), path))
    if not entries or len(entries) > MAX_EXPORT_FILES or total > MAX_EXPORT_BYTES:
        raise JobError("export refused", "The export is empty or larger than its caps.")
    return entries


def attributes_refused(text: bytes) -> bool:
    """A .gitattributes text sets (or unsets, or macros) an attribute an export must never see: any export-*, filter,
    ident or working-tree-encoding, in any spelling (-name, !name, name=value), on any non-comment line."""
    for line in text.decode("utf-8", "replace").splitlines():
        words = line.strip().split()
        if not words or words[0].startswith("#"):
            continue
        for word in words[1:] if not words[0].startswith("[attr]") else words:
            name = word.removeprefix("[attr]").lstrip("-!").split("=", 1)[0].lower()
            if name.startswith("export-") or name in REFUSED_ATTRIBUTES:
                return True
    return False


def attributes_refusal(git, repo: Path, commit: str, paths: tuple, entries: list[Entry]) -> None:
    """C0 (c): a committed .gitattributes that applies to the export (at the root, in a folder above a path, or inside)
    may not use export-, filter, ident or working-tree-encoding attributes (they drop, rewrite or run something on
    files). The hash check after the export is the real guarantee; this refuses early, with a sentence."""
    folders = {""}
    for path in paths:
        parts = path.split("/")[:-1]
        folders |= {"/".join(parts[:i]) for i in range(1, len(parts) + 1)}
    candidates = {f"{f}/.gitattributes" if f else ".gitattributes" for f in folders}
    candidates |= {e.path for e in entries if e.path.rsplit("/", 1)[-1].casefold() == ".gitattributes"}
    for path in sorted(candidates):
        done = git(repo, ["cat-file", "-p", f"{commit}:{path}"])
        if done.code == 0 and attributes_refused(done.out):
            raise JobError("export refused", "A committed .gitattributes changes what an export holds (export-, filter, "
                                             "ident or working-tree-encoding): refused.")


def blob_sha(data: bytes, length: int) -> str:
    header = b"blob %d\0" % len(data)
    return (hashlib.sha1(header + data) if length == 40 else hashlib.sha256(header + data)).hexdigest()


def export_tree(git, repo: Path, commit: str, paths: tuple, dest: Path) -> str:
    """Export `paths` of `commit` into the NEW folder `dest`: every listed blob is written from ONE `git cat-file --batch`
    (raw object bytes: git applies no attribute, filter, smudge or eol conversion there, whatever the repo's
    .gitattributes, $GIT_DIR/info/attributes or core.attributesFile say; fix round M1: `git archive` ran them before any
    check could refuse), each checked against its blob id and size, regular files only at their listed safe paths, then
    made read-only. Returns the sha256 of the listing (paths, modes and blob ids). On ANY refusal or failure `dest` is
    deleted and JobError is raised: nothing half-exported is ever left to run."""
    entries = list_tree(git, repo, commit, paths)
    attributes_refusal(git, repo, commit, paths, entries)
    try:
        dest.mkdir()  # new: it inherits the private launch folder's ACL
    except FileExistsError:
        raise JobError("export refused", "The export's folder already exists.") from None  # (never ours to delete)
    try:
        request = "".join(f"{e.sha}\n" for e in entries).encode("ascii")
        done = git(repo, ["-c", f"core.attributesFile={os.devnull}", "-c", "core.autocrlf=false", "-c", "core.eol=lf",
                          "cat-file", "--batch"], stdin=request,
                   max_out=sum(e.size for e in entries) + 128 * len(entries) + 1)
        if done.code != 0:
            raise JobError("export refused", "git did not export the job's code.")
        _write_blobs(done.out, dest, entries)
        return hashlib.sha256(json.dumps([[e.path, e.mode, e.sha] for e in entries]).encode()).hexdigest()
    except BaseException:
        remove_tree(dest)
        raise


def _write_blobs(out: bytes, dest: Path, entries: list) -> None:
    """cat-file --batch's answer, in request order: "<sha> blob <size>\n<bytes>\n" per entry, nothing else."""
    mismatch = JobError("export refused", "A file in the export does not match the committed file.")
    pos = 0
    for e in entries:
        nl = out.find(b"\n", pos, pos + 200)
        if nl < 0:
            raise mismatch
        header = out[pos:nl].decode("ascii", "replace").split(" ")
        if len(header) != 3 or header[0] != e.sha or header[1] != "blob" or header[2] != str(e.size):
            raise mismatch  # (a missing object, another type, another size)
        data = out[nl + 1:nl + 1 + e.size]
        if len(data) != e.size or out[nl + 1 + e.size:nl + 2 + e.size] != b"\n" or blob_sha(data, len(e.sha)) != e.sha:
            raise mismatch
        pos = nl + 2 + e.size
        target = dest.joinpath(*e.path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "xb") as handle:  # a new regular file (safe paths, no case twins: list_tree refused those)
            handle.write(data)
        os.chmod(target, stat.S_IREAD)  # fix round L6: read-only (remove_tree clears it)
    if pos != len(out):
        raise JobError("export refused", "git's export held more than the committed files.")


def _clear_and_retry(func, path, _exc) -> None:
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)  # (never through a link: rmtree hands over the entry itself)
        func(path)
    except OSError:
        pass  # what stays is the caller's to report (it checks whether the folder is gone)


def remove_tree(path) -> None:
    """Delete a job folder whose export is read-only (fix round L6): a read-only entry is made writable, then retried."""
    shutil.rmtree(path, onexc=_clear_and_retry)


# --- the parsers -------------------------------------------------------------------------------------------------------------
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _strict_json(raw: bytes):
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(items)

    def constant(name):
        raise ValueError(f"{name} is not JSON")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _at(doc, path: tuple):
    for key in path:
        if not isinstance(doc, dict) or key not in doc:
            return None
        doc = doc[key]
    return doc


def _value(value, kind):
    if kind == "bool":
        return value if type(value) is bool else None
    if isinstance(kind, tuple) and kind[0] == "label":
        return value if isinstance(value, str) and value in kind[1] else None
    if type(value) is bool or not isinstance(value, (int, float)):
        return None
    if kind == "int":
        return value if type(value) is int and 0 <= value <= SUMMARY_MAX else None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if -SUMMARY_MAX <= value <= SUMMARY_MAX else None


def summary_from(doc, job_id: str) -> dict:
    """{field: value} for every allowlisted field found with its kind; anything else in the document is never looked at."""
    out: dict = {}
    for field, (paths, kind) in SUMMARY_FIELDS.get(job_id, {}).items():
        values = [_value(_at(doc, path), kind) for path in paths]
        if any(v is None for v in values):
            continue
        if len(values) == 1:
            out[field] = values[0]
        elif kind in ("int", "number"):
            total = sum(values)
            if _value(total, kind) is not None:
                out[field] = total
    return out


def read_summary(path: Path, job_id: str) -> tuple[str, dict | None]:
    """("ok", summary) | ("missing" | "invalid" | "oversized", None). The file is the job's own (its content is the code
    under test's word), read once with a size cap, never through a link, and ALWAYS deleted afterwards. Its folder must be a
    real folder (review R7: never a junction, through which the delete would reach somewhere else)."""
    try:
        parent = os.lstat(path.parent)
    except OSError:
        return "missing", None
    if not stat.S_ISDIR(parent.st_mode) or getattr(parent, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return "invalid", None  # (nothing read, nothing deleted)
    try:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return "missing", None
        except OSError:
            return "invalid", None
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
            return "invalid", None
        if info.st_size > MAX_SUMMARY_BYTES:
            return "oversized", None
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_SUMMARY_BYTES + 1)
        except OSError:
            return "invalid", None
        if len(raw) > MAX_SUMMARY_BYTES:
            return "oversized", None
        try:
            doc = _strict_json(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return "invalid", None
        if not isinstance(doc, dict):
            return "invalid", None
        return "ok", summary_from(doc, job_id)
    finally:
        try:
            if os.path.lexists(path):
                os.unlink(path)
        except OSError:
            pass


# --- the app's port (plan 3.5 as changed by C0 d) ------------------------------------------------------------------------------
MIB_TCP_STATE_LISTEN, MIB_TCP_STATE_ESTAB = 2, 5
LOOPBACK = "127.0.0.1"
HEALTH_PATH = "/api/agents/health"
HEALTH_TIMEOUT_S = 2.0  # review R5: at most MAX_CANDIDATES x 2 s inside the prepare
MAX_CANDIDATES = 4
NO_PORT = "The app isn't running, so the soak has no port to watch."
PORT_CHANGED = "The app's port changed or the app stopped since the summary was shown: prepare the job again."


@dataclass(frozen=True)
class TcpRow:
    state: int
    local: str
    local_port: int
    remote: str
    remote_port: int
    pid: int


def find_app_port(key: bytes, peer: tuple | None, *, table: Callable[[], list] | None = None,
                  created: Callable[[int], "int | None"] | None = None,
                  health: Callable[[bytes, int], bool] | None = None) -> int | None:
    """The app's (server.py's) port, found while the collector handles the app's own signed request: `peer` is (the
    collector's port, the client's port) of that open connection. The client's pid is the owner of the ESTABLISHED
    loopback row (client port -> collector port), matched by the socket (never by a started pid: the venv's python is a
    redirector); its loopback LISTEN ports are the candidates; one is accepted only when a signed GET /api/agents/health
    to it answers 200 with a proof that verifies with the app key, and the pid is still the same process (its creation
    time) afterwards. None when any step fails. The real table, process times and health call refuse under tests."""
    if not (isinstance(peer, tuple) and len(peer) == 2 and all(type(p) is int and 0 < p < 65536 for p in peer)):
        return None
    collector_port, client_port = peer
    table = table or tcp_table
    created = created or process_created
    health = health or signed_health
    try:
        rows = table()
    except OSError:
        return None
    owners = {r.pid for r in rows if r.state == MIB_TCP_STATE_ESTAB and r.local == LOOPBACK and r.remote == LOOPBACK
              and r.local_port == client_port and r.remote_port == collector_port}
    if len(owners) != 1:
        return None
    pid = owners.pop()
    try:  # review R4: any failure of a lookup is "no port", never a handler error
        began = created(pid)
        if not pid or began is None:
            return None
        candidates = sorted({r.local_port for r in rows if r.state == MIB_TCP_STATE_LISTEN and r.pid == pid
                             and r.local == LOOPBACK and r.local_port != collector_port})[:MAX_CANDIDATES]
        for port in candidates:
            if health(key, port) and created(pid) == began:
                return port
    except Exception:  # noqa: BLE001
        return None
    return None


def _under_test() -> bool:
    import sys
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


class RealLookupRefused(RuntimeError):
    """The real TCP table, process times or a real health call were asked for under tests."""


def tcp_table() -> list[TcpRow]:  # pragma: no cover - Windows API; tests inject a table
    """Every IPv4 TCP row with its owning pid (GetExtendedTcpTable, TCP_TABLE_OWNER_PID_ALL; C0 d measured ~1 ms)."""
    if _under_test():
        raise RealLookupRefused("the real TCP table is not read in tests")
    import ctypes
    from ctypes import wintypes

    class Row(ctypes.Structure):
        _fields_ = [("state", wintypes.DWORD), ("laddr", wintypes.DWORD), ("lport", wintypes.DWORD),
                    ("raddr", wintypes.DWORD), ("rport", wintypes.DWORD), ("pid", wintypes.DWORD)]

    iphlp = ctypes.WinDLL("iphlpapi")
    iphlp.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                                          wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    iphlp.GetExtendedTcpTable.restype = wintypes.DWORD
    size = wintypes.DWORD(0)
    for _ in range(5):
        buf = ctypes.create_string_buffer(size.value or 65536)
        size = wintypes.DWORD(len(buf))
        rc = iphlp.GetExtendedTcpTable(buf, ctypes.byref(size), False, socket.AF_INET, 5, 0)
        if rc == 0:
            count = ctypes.c_uint32.from_buffer(buf).value
            rows = (Row * count).from_buffer(buf, 4)
            port = lambda raw: socket.ntohs(raw & 0xFFFF)  # noqa: E731
            addr = lambda raw: socket.inet_ntoa(int(raw).to_bytes(4, "little"))  # noqa: E731
            return [TcpRow(r.state, addr(r.laddr), port(r.lport), addr(r.raddr), port(r.rport), r.pid) for r in rows]
        if rc != 122:  # ERROR_INSUFFICIENT_BUFFER
            raise OSError(rc, "GetExtendedTcpTable failed")
    raise OSError(122, "the TCP table kept growing")


def process_created(pid: int) -> int | None:  # pragma: no cover - Windows API; tests inject it
    if _under_test():
        raise RealLookupRefused("real process times are not read in tests")
    from .launch_jobs import real_jobs
    return real_jobs().created(pid)


def signed_health(key: bytes, port: int) -> bool:
    """One signed GET /api/agents/health to 127.0.0.1:<port>, as tools/agents_soak.api_get makes it: True only for a 200
    whose X-MC-Auth-Response proof verifies with the app key (a squatter without the app secret can't make one). Tests
    run it against their own loopback server on a test port."""
    import http.client

    from . import api
    header = api.sign_api_request(key, "GET", HEALTH_PATH)
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=HEALTH_TIMEOUT_S)
    try:
        conn.request("GET", HEALTH_PATH, headers={"X-MC-Auth": header})
        response = conn.getresponse()
        body = response.read(1024 * 1024)
        status, proof = response.status, response.getheader("X-MC-Auth-Response")
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()
    return status == 200 and api.verify_api_response(key, header, status, body, proof)
