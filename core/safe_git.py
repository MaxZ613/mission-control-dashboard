"""git in a project folder without letting that folder run programs (widget improvements, wi-common "Safe git").

The projects list (core/projects_list.py) passes only Hello-approved launch repos, but a repo's own `.git/config` (or a
file it includes) can still name programs git runs on a plain `git status`: a `core.fsmonitor` command, a `filter.*`
clean or smudge driver picked by `.gitattributes`, `diff.external`, a textconv, hooks. Every git call the widgets make
goes through `run(repo, args, timeout)`, which:
  * runs git from its absolute path with an argument list: no shell, no console window, stdin closed;
  * builds a NEW environment from an allowlist, with no inherited GIT_* variable and git's system and global config off;
  * passes the launcher's own flags (core/agents/launcher.py SNAPSHOT_IDENTITY: no hooks, no fsmonitor, no signing) and
    switches off the rest (untracked cache, external diff, pager, every transport protocol, credential helpers), plus
    `--no-optional-locks`, and `--no-ext-diff --no-textconv` on log, diff and show;
  * refuses ("unsafe config") a repo whose config, includes followed, defines a filter, a diff command or textconv, a
    merge driver or core.sshCommand: a `-c` cannot switch off a driver whose name it does not know; and (wi-c fix
    round F2) any per-protocol allow (more specific than our `-c protocol.allow=never`), a remote's upload-pack or
    receive-pack program, a url rewrite (insteadOf / pushInsteadOf), core.gitProxy or a credential.* key;
  * sets GIT_NO_LAZY_FETCH=1, so a partial clone never fetches a missing object (wi-c fix round F2);
  * keeps git's safe.directory ownership check ("unsafe repo");
  * answers only fixed reasons, never git's stderr or a path.
`hardened_env()` gives the same environment with the same `-c` overrides as GIT_CONFIG_COUNT/KEY_n/VALUE_n, for tools
that start git themselves (gh).

Stage 5.1 SG: the agents' git (core/agents/launcher.GitRunner and loops.LoopGitRunner) starts git itself, with its own
arguments, so it takes `agent_env()` (the same allowlist and overrides as GIT_CONFIG_COUNT entries, plus AGENT_FLAGS) and
calls `agent_check()` before each command: a repo whose config, includes followed, holds a key UNSAFE_KEY or
AGENT_UNSAFE_KEY names (config-based hooks, signature programs, editors... git 2.56 runs `hook.<name>.command` whatever
core.hooksPath says, and `log`/`show` run gpg.program when log.showSignature is set), a diff.external, or a
core.fsmonitor command, is refused with one plain sentence naming the keys. Nothing above changes for the widgets'
callers.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from core.agents import launcher  # read-only: the launcher's flags and its process-tree kill (stage 5.1 owns it)

GIT_TIMEOUT_S = 60.0  # read at call time (the launcher's GitRunner rule), so tests can lower it
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
ENV_ALLOW = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA")
FIXED_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
             "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}  # no lazy fetch in a partial clone (wi-c F2)
LAUNCHER_KEYS = ("commit.gpgsign", "core.hooksPath", "core.fsmonitor")
LAUNCHER_FLAGS = tuple(value for value in launcher.SNAPSHOT_IDENTITY if value.split("=", 1)[0] in LAUNCHER_KEYS)
PROTOCOLS = ("file", "ext", "ssh", "git", "http", "https")
EXTRA_FLAGS = ("core.untrackedCache=false", "diff.external=", "core.pager=cat", "protocol.allow=never",
               *(f"protocol.{name}.allow=never" for name in PROTOCOLS),  # wi-c F2: each also beats a per-protocol allow
               "credential.helper=",
               # SG fix round M2: a repo's log.showSignature=true makes `log` verify a signed commit, which runs the
               # repo's gpg.program (measured, git 2.56); the widgets' `log` calls (stage progress) switch it off too
               "log.showSignature=false")
CONFIG_OVERRIDES = LAUNCHER_FLAGS + EXTRA_FLAGS
DIFF_COMMANDS = frozenset({"log", "diff", "show"})
# what a -c cannot switch off (git lower-cases the section and the key; a subsection keeps its case)
# wi-c F2: and what could start a transport or a program, or send the GitHub remote elsewhere: a per-protocol allow, a
# remote's upload/receive-pack, a url rewrite, core.gitProxy, credential.* (our own -c flags are "command" scope: skipped)
UNSAFE_KEY = re.compile(r"filter\..*|diff\..*\.(command|textconv)|merge\..*\.driver|core\.sshcommand"
                        r"|protocol\..*\.allow|remote\..*\.(uploadpack|receivepack)|url\..*\.(insteadof|pushinsteadof)"
                        r"|core\.gitproxy|credential\..*", re.IGNORECASE)
COMMAND_SCOPE = b"command"  # `-c` flags (ours), listed by --show-scope; a repo cannot write this scope

REASON_GIT_MISSING = "git missing"
REASON_TIMEOUT = "timeout"
REASON_UNSAFE_CONFIG = "unsafe config"
REASON_UNSAFE_REPO = "unsafe repo"
REASON_NOT_A_REPO = "not a repo"
REASON_FAILED = "git failed"
REASONS = (REASON_GIT_MISSING, REASON_TIMEOUT, REASON_UNSAFE_CONFIG, REASON_UNSAFE_REPO, REASON_NOT_A_REPO, REASON_FAILED)


@dataclass(frozen=True)
class GitAnswer:
    ok: bool
    out: bytes = b""  # stdout (bounded); stderr is never kept
    reason: str | None = None  # None when ok; else one of REASONS
    code: int | None = None

    def text(self) -> str:
        return self.out.decode("utf-8", "replace")


def build_env() -> dict[str, str]:
    """A new environment: the allowlisted variables only (no GIT_*), plus FIXED_ENV."""
    allow = {name.upper() for name in ENV_ALLOW}
    env = {key: value for key, value in os.environ.items() if key.upper() in allow}
    env.update(FIXED_ENV)
    return env


def hardened_env() -> dict[str, str]:
    """build_env() plus CONFIG_OVERRIDES as GIT_CONFIG_COUNT / GIT_CONFIG_KEY_n / GIT_CONFIG_VALUE_n (for gh, which runs
    git itself and takes no -c)."""
    env = build_env()
    env["GIT_CONFIG_COUNT"] = str(len(CONFIG_OVERRIDES))
    for index, flag in enumerate(CONFIG_OVERRIDES):
        key, value = flag.split("=", 1)
        env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
    return env


def git_exe(env: dict[str, str]) -> str | None:
    """git's absolute path, looked up on the allowlisted PATH."""
    found = shutil.which("git", path=env.get("PATH"))
    return os.path.abspath(found) if found else None


def command(exe: str, args: list[str]) -> list[str]:
    """The full argument list: git, --no-optional-locks, every -c override, then `args` (with --no-ext-diff and
    --no-textconv after a log, diff or show)."""
    flags = [item for flag in CONFIG_OVERRIDES for item in ("-c", flag)]
    args = list(args)
    if args and args[0] in DIFF_COMMANDS:
        args = [args[0], "--no-ext-diff", "--no-textconv", *args[1:]]
    return [exe, "--no-optional-locks", *flags, *args]


def failure_reason(stderr: bytes) -> str:
    """A fixed reason for a failed git call (git's text is read here and dropped)."""
    text = stderr.decode("utf-8", "replace").lower()
    if "dubious ownership" in text or "safe.directory" in text:
        return REASON_UNSAFE_REPO
    if "not a git repository" in text:
        return REASON_NOT_A_REPO
    return REASON_FAILED


def unsafe_keys(listing: bytes) -> bool:
    """True when `git config --list --show-scope --includes -z` lists a key UNSAFE_KEY matches. With -z, git 2.56 writes
    `scope NUL key LF value NUL` (a key without a value has no LF); a value cannot hold a NUL. Every NUL-separated field's
    first line is checked, so a scope field (a plain word) never matches and no key can hide. An entry right after the
    `command` scope is one of our own -c flags (protocol.*.allow=never, credential.helper=) and is skipped: a key needs a
    dot, so a field that is exactly `command` is always a scope."""
    previous = b""
    for field in listing.split(b"\0"):
        key = field.split(b"\n", 1)[0].decode("utf-8", "replace")
        if previous != COMMAND_SCOPE and UNSAFE_KEY.fullmatch(key):
            return True
        previous = field
    return False


def _call(exe: str, repo: Path, argv: list[str], env: dict[str, str], timeout: float) -> GitAnswer:
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            # stdout and stderr go to files, not pipes: a grandchild holding a pipe can't hang the wait (launcher S7)
            proc = subprocess.Popen(argv, cwd=str(repo), stdout=out, stderr=err, stdin=subprocess.DEVNULL, env=env,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                launcher._kill_tree(proc)  # by its pid, the whole tree (never by image name)
                return GitAnswer(False, reason=REASON_TIMEOUT)
            out.seek(0)
            data = out.read(MAX_OUTPUT_BYTES)
            if code != 0:
                err.seek(0)
                return GitAnswer(False, reason=failure_reason(err.read(MAX_STDERR_BYTES)), code=code)
            return GitAnswer(True, data, code=0)
    except OSError:  # git could not start (or the folder is gone)
        return GitAnswer(False, reason=REASON_GIT_MISSING)


def run(repo, args: list[str], timeout: float | None = None) -> GitAnswer:
    """git `args` in `repo`, hardened as the module says. Never raises; never returns stderr or a path."""
    timeout = GIT_TIMEOUT_S if timeout is None else timeout  # read at call time
    env = build_env()
    exe = git_exe(env)
    if exe is None:
        return GitAnswer(False, reason=REASON_GIT_MISSING)
    repo = Path(repo)
    listing = _call(exe, repo, command(exe, ["config", "--list", "--show-scope", "--includes", "-z"]), env, timeout)
    if not listing.ok:
        return listing
    # SG fix round M2: a listing that fills the read limit may be cut, and a padded config could hide a key past the cut
    if len(listing.out) >= MAX_OUTPUT_BYTES or unsafe_keys(listing.out):
        return GitAnswer(False, reason=REASON_UNSAFE_CONFIG)
    return _call(exe, repo, command(exe, args), env, timeout)


# --- the agents' git (stage 5.1 SG) -----------------------------------------------------------------------------------------
# What the agents' commands also switch off by name (log.showSignature=false is in CONFIG_OVERRIDES since the fix round):
# auto gc and maintenance run after a commit, submodules recurse, and a status or diff looks inside a submodule or nested
# repo by starting git THERE, under that repo's own config, which this check never read (fix round M1).
AGENT_FLAGS = ("tag.gpgSign=false", "gc.auto=0", "maintenance.auto=false", "submodule.recurse=false",
               "diff.ignoreSubmodules=all")
# An empty diff.external makes a plain `git diff` (one without --no-ext-diff, which safe_git.command always adds) fail
# with 128 (measured, git 2.56), so the agents' git leaves it out and refuses a repo's diff.external instead.
AGENT_DROPPED = ("diff.external=",)
# What runs a program and no -c can switch off by a name we know (a hook's friendly name is the repo's own), or what we
# refuse rather than override. (UNSAFE_KEY's keys are refused too.)
AGENT_UNSAFE_KEY = re.compile(r"hook\..*|gpg\..*program|gpg\.ssh\.defaultkeycommand|core\.(editor|askpass|alternaterefscommand)"
                              r"|sequence\.editor|gc\.recentobjectshook|trailer\..*\.(cmd|command)|diff\.external"
                              r"|includeif\..*", re.IGNORECASE)
# (SG review R1: an `includeIf "onbranch:..."` file is not in the listing taken on the repo's own branch, but `worktree
# add -b <that branch>` reads it for its checkout, so a smudge filter there ran. Any conditional include is refused: what
# it adds depends on a branch, a folder or a remote that may differ between the check and the command.)
FSMONITOR_KEY = "core.fsmonitor"  # a boolean picks git's own daemon (overridden off anyway); any other value is a program
GIT_BOOLEAN = re.compile(r"true|false|yes|no|on|off|[+-]?[0-9]+|", re.IGNORECASE)
AGENT_REFUSED = 125  # the agents' runners' exit code for a refused repo (git itself never exits 125)
MAX_NAMES_SHOWN = 6
REFUSAL_START = "This repo's git settings run programs; the dashboard won't use it until they're removed: "
REFUSAL_UNREADABLE = "This repo's git settings could not be checked, so the dashboard won't use it."
AGENT_FAILED = 126  # the check itself could not run (git missing, timed out, or failed): never git's own exit code
# (fix round, planner item 4) git refuses a repo another user owns unless safe.directory names it, and the agents' git
# reads no global config, so no safe.directory applies; git's own text is read for this one case and dropped
DUBIOUS_OWNERSHIP = ("This repo belongs to another Windows user; git won't use it without safe.directory, which the "
                     "dashboard keeps off.")


def agent_failure(stderr: bytes) -> str | None:
    """The plain sentence for a failed agents' git command, from git's stderr (read here and dropped), or None."""
    return DUBIOUS_OWNERSHIP if failure_reason(stderr) == REASON_UNSAFE_REPO else None


@dataclass(frozen=True)
class AgentCheck:
    code: int  # 0: the repo may be used; else the exit code the runner answers with
    sentence: str | None = None  # the plain refusal, when the repo's settings run programs (or could not be read)


def agent_flags() -> tuple[str, ...]:
    """CONFIG_OVERRIDES (minus AGENT_DROPPED) and AGENT_FLAGS: what every agents' git command runs with."""
    return tuple(flag for flag in CONFIG_OVERRIDES if flag not in AGENT_DROPPED) + AGENT_FLAGS


def agent_env() -> dict[str, str]:
    """build_env() plus agent_flags() as GIT_CONFIG_COUNT entries ("command" scope, like -c): the agents' runners keep
    their callers' arguments as they are."""
    env = build_env()
    flags = agent_flags()
    env["GIT_CONFIG_COUNT"] = str(len(flags))
    for index, flag in enumerate(flags):
        key, value = flag.split("=", 1)
        env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
    return env


def shown_name(key: str) -> str:
    """A key as the refusal names it: letters, digits and . _ - : / only (a subsection is the repo's text)."""
    return re.sub(r"[^A-Za-z0-9._:/-]", "?", key)[:80]


def program_keys(listing: bytes) -> list[str] | None:
    """The sorted names of the keys in `git config --list --show-scope --includes -z` (`scope NUL key LF value NUL` per
    entry; a key without a value has no LF) that run programs: UNSAFE_KEY, AGENT_UNSAFE_KEY, or a core.fsmonitor that is
    not a boolean. Our own entries ("command" scope) are skipped. None when the listing is not in that shape."""
    fields = listing.split(b"\0")
    if fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        return None
    found = set()
    for scope, entry in zip(fields[0::2], fields[1::2]):
        if scope == COMMAND_SCOPE:
            continue
        raw_key, has_value, raw_value = entry.partition(b"\n")
        key = raw_key.decode("utf-8", "replace")
        fsmonitor = key.lower() == FSMONITOR_KEY and has_value \
            and not GIT_BOOLEAN.fullmatch(raw_value.decode("utf-8", "replace").strip())
        if UNSAFE_KEY.fullmatch(key) or AGENT_UNSAFE_KEY.fullmatch(key) or fsmonitor:
            found.add(shown_name(key))
    return sorted(found)


def refusal_sentence(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_NAMES_SHOWN])
    more = len(names) - MAX_NAMES_SHOWN
    return REFUSAL_START + shown + (f", and {more} more" if more > 0 else "") + "."


def agent_check(exe: str, cwd, env: dict[str, str], timeout: float) -> AgentCheck:
    """Before an agents' git command in `cwd`: list the config git would use there (with `env`, includes followed) and
    refuse a repo whose settings run programs. A listing git could not give answers AGENT_FAILED (126, whatever git's
    own exit code: fix round L2), with the dubious-ownership sentence when that was git's reason; one too long to read
    in full, or in another shape, is refused (fail closed)."""
    listing = _call(exe, Path(cwd), [exe, "config", "--list", "--show-scope", "--includes", "-z"], env, timeout)
    if not listing.ok:
        return AgentCheck(AGENT_FAILED, DUBIOUS_OWNERSHIP if listing.reason == REASON_UNSAFE_REPO else None)
    names = program_keys(listing.out) if len(listing.out) < MAX_OUTPUT_BYTES else None
    if names is None:
        return AgentCheck(AGENT_REFUSED, REFUSAL_UNREADABLE)
    if names:
        return AgentCheck(AGENT_REFUSED, refusal_sentence(names))
    return AgentCheck(0)
