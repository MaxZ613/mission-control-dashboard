"""Stage 4 B8b: the stage-end checks (docs/briefs/s4-b8b-scores.md, its "Draft 2: binding changes" win).

The pure parts of the launcher's one script template, `pipeline-templates/stage-end-checks.json`: its parser, the
toolchain (which absolute executables run it), the child's environment (built new from an allowlist), the dev-server slot
probe and the count parsers. The flow (prepare, start, the per-command driver in tick, the end) is the launcher's.

What this does and does not protect: the allowlists below decide which TOP-LEVEL programs the collector starts (an absolute
python, node, git or pnpm outside any worktree, never a .cmd/.bat/.ps1 or a shell) and which environment variables they see
(no secrets, a temp home). The code under test is agent-written and runs from the worktree: pytest, Vitest and Playwright
run it, and it can run anything the user can. That is why the template is in the any-command class and every launch of it
is a Hello-approved summary that lists each resolved command.

Counts are parsed from the run's own output (a bounded tail of stdout, deleted after parsing), so they are only as true as
that output: the code under test can print a fake summary line. They are labelled as the run's own output everywhere.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import schema

CHECKS_ID = "stage-end-checks"
SCRIPT_KIND = "script"
SCRIPT_KEYS = frozenset({"id", "kind", "title", "commands"})
COMMAND_KEYS = frozenset({"name", "argv", "cwd", "timeout_s", "check"})
COMMAND_REQUIRED = frozenset({"name", "argv", "cwd", "timeout_s"})
TOOLS = ("python", "node", "git", "pnpm")  # the only programs a command may start (resolved to absolute paths)
CHECK_KINDS = ("pytest", "verify", "e2e")  # which parser reads a check's output; a command without one is setup
CWDS = (".", "frontend")
ARG_PLACEHOLDERS = frozenset({"pnpm_store"})  # the only placeholder an argument may hold
# arguments that would turn a tool into an interpreter of an inline string (belt and braces: the template is committed
# and Hello-approved, and the code under test can run anything anyway)
REFUSED_ARGS = frozenset({"-c", "-e", "--eval", "-p", "--print", "-r", "--require", "--import", "dlx", "exec", "x",
                          "--config", "-C", "--exec-path", "--upload-pack", "--receive-pack", "--config-env"})
# the short switches above also refuse their attached form (-cimport, -e1); every switch also its --name=value form
REFUSED_SHORT = frozenset(a for a in REFUSED_ARGS if len(a) == 2 and a[0] == "-")
REFUSED_SUFFIXES = (".cmd", ".bat", ".ps1", ".vbs", ".js", ".cjs", ".mjs", ".com")  # never a top-level program
REFUSED_NAMES = frozenset({"cmd.exe", "powershell.exe", "pwsh.exe", "wscript.exe", "cscript.exe", "bash.exe", "sh.exe",
                           "conhost.exe"})
MAX_COMMANDS = 8
MAX_ARGS = 24
MIN_TIMEOUT_S, MAX_TIMEOUT_S = 10, 7200
WALL_MARGIN_S = 300  # prepare refuses when the timeouts plus this exceed the settings' wall_s (Draft 2 M8)
TAIL_BYTES = 64 * 1024  # the bounded output tail the parser reads (the rest of the file is never read)
MAX_OUTPUT_BYTES = 256 * 1024 * 1024  # a command writing more is ended (its job terminated)
MAX_LINE = 400
SLOTS = range(1, 10)
VITE_BASE, DEMO_BASE = 5173, 8100
ARG_RX = re.compile(r"[A-Za-z0-9_.:=@/+-]{1,80}|\{[a-z_]{1,32}\}")
# wi-i2: a template's optional `about`, one plain sentence the summary shows as `About: <it>` right after the title line
# (a saved job's, the restart's and this script's; Hello signs it with the rest). The title's characters, widened by
# sentence punctuation only: ";" and ":" (clauses, "e.g. x: y" after a comma), "!" and "?" (plain sentences), "/" (and/or,
# pass/fail) and "%" and "+" (CPU %, "pytest + verify"). Never "$" (it reads as a variable), quotes, backslashes, braces
# (placeholders), "<>&", "#*[]`" or "=" (key=value). It starts with a letter or digit (no leading space: an indented line
# is a different row), and it never opens with a "Key: " look (title characters then ": "). The real guards are "no
# newline" and the headline's column-0 rule (the line always starts "About: "); the key-look rule is belt and braces.
ABOUT_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.,()'\-;:!?/%+]{0,159}")
ABOUT_KEY_RX = re.compile(r"[A-Za-z0-9 _()'-]{1,60}: ")
SCRIPT_OPTIONAL = frozenset({"about"})
ABOUT_RULE = ("one plain sentence: 1 to 160 letters, digits, spaces and plain punctuation, starting with a letter or "
              "digit, with single spaces, and not opening like a 'Key: value' line")


def check_about(value) -> bool:
    """wi-i2: a template's `about` (shared by saved jobs, core/agents/jobs.py, and the script template below)."""
    if not isinstance(value, str) or value.endswith(" ") or "  " in value:  # single spaces, none trailing
        return False
    return ABOUT_RX.fullmatch(value) is not None and ABOUT_KEY_RX.match(value) is None


class ToolchainError(Exception):
    """A missing or refused tool: one fixed message (never a path from outside)."""

    def __init__(self, error: str, message: str):
        super().__init__(message)
        self.error, self.message = error, message


@dataclass(frozen=True)
class Command:
    name: str
    check: str | None  # pytest | verify | e2e, or None for a setup step (a failed one skips the rest)
    argv: tuple  # symbolic: argv[0] is a TOOLS name, the rest literal arguments or {pnpm_store}
    cwd: str
    timeout_s: int


@dataclass(frozen=True)
class ScriptTemplate:
    """The stage-end checks template. Shaped like launcher.Template where the options list and the next-step code read
    it (id, title, version, models, params, placeholders, may_run_commands)."""
    id: str
    title: str
    commands: tuple
    version: str
    kind: str = SCRIPT_KIND
    models: tuple = ()
    report_path: None = None
    about: str | None = None  # wi-i2: the summary's About line (None: no line)

    @property
    def params(self) -> set:
        return set()

    @property
    def placeholders(self) -> set:
        return set()

    @property
    def may_run_commands(self) -> bool:
        return True  # Draft 2 M9: it runs code from the worktree (the any-command class)

    @property
    def timeout_total(self) -> int:
        return sum(c.timeout_s for c in self.commands)


def refused_arg(arg: str) -> bool:
    """A refused switch in any spelling: exact, `--name=value`, or a short switch with its value attached."""
    return (arg in REFUSED_ARGS or arg.split("=", 1)[0] in REFUSED_ARGS
            or (not arg.startswith("--") and arg[:2] in REFUSED_SHORT))


def check_arg(arg: str) -> bool:
    if not isinstance(arg, str) or not ARG_RX.fullmatch(arg) or refused_arg(arg):
        return False
    if arg.startswith("{"):
        return arg[1:-1] in ARG_PLACEHOLDERS
    return "{" not in arg and "}" not in arg and ".." not in arg.split("/")


def parse_script_template(doc: dict, raw: bytes, expect_id: str, refuse: Callable[[str], Exception]) -> ScriptTemplate:
    """The script template's strict shape. `refuse(message)` makes the launcher's TemplateError."""
    if expect_id != CHECKS_ID or doc.get("id") != CHECKS_ID:
        raise refuse("Only the stage-end checks template may be a script.")
    if not SCRIPT_KEYS <= set(doc) or set(doc) - SCRIPT_KEYS - SCRIPT_OPTIONAL or doc["kind"] != SCRIPT_KIND:
        raise refuse("The script template's keys are not id, kind, title, commands and an optional about.")
    if "about" in doc and not check_about(doc["about"]):
        raise refuse(f"The template's about is not {ABOUT_RULE}.")
    title = doc["title"]
    if not isinstance(title, str) or not re.fullmatch(r"[A-Za-z0-9 _.,()'-]{1,60}", title):
        raise refuse("The template's title is not plain text.")
    items = doc["commands"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_COMMANDS:
        raise refuse("The script template's commands are not a list of 1 to 8 commands.")
    commands, names = [], set()
    for item in items:
        if not isinstance(item, dict) or set(item) - COMMAND_KEYS or not COMMAND_REQUIRED <= set(item):
            raise refuse("A command is not {name, argv, cwd, timeout_s, check}.")
        name, argv, cwd, timeout, check = (item["name"], item["argv"], item["cwd"], item["timeout_s"],
                                           item.get("check"))
        if not isinstance(name, str) or not schema.COMMAND_NAME_RX.fullmatch(name) or name in names:
            raise refuse("A command's name is not a unique short word.")
        if not isinstance(argv, list) or not 1 <= len(argv) <= MAX_ARGS or argv[0] not in TOOLS \
                or not all(check_arg(a) for a in argv[1:]):
            raise refuse("A command's argv is not an allowed tool with plain arguments.")
        if cwd not in CWDS:
            raise refuse("A command's cwd is not . or frontend.")
        if type(timeout) is not int or not MIN_TIMEOUT_S <= timeout <= MAX_TIMEOUT_S:
            raise refuse("A command's timeout_s is not a number of seconds from 10 to 7200.")
        if check is not None and check not in CHECK_KINDS:
            raise refuse("A command's check is not pytest, verify or e2e.")
        names.add(name)
        commands.append(Command(name, check, tuple(argv), cwd, timeout))
    if not any(c.check for c in commands):
        raise refuse("The script template runs no check.")
    return ScriptTemplate(CHECKS_ID, title, tuple(commands), hashlib.sha256(raw).hexdigest(), about=doc.get("about"))


# --- the toolchain (H1, H3) --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Toolchain:
    python: str  # the MAIN checkout's venv python (never a worktree's: Draft 2 H3)
    node: str
    git: str
    pnpm: tuple  # (pnpm.exe,) or (node.exe, pnpm.cjs) when the pnpm found is a shim (Draft 2 H1)
    pnpm_store: str  # the real pnpm store's ROOT (pnpm picks its vN itself; install runs --offline, copying, Draft 2 H2)
    browsers: str  # PLAYWRIGHT_BROWSERS_PATH, from the collector's own LOCALAPPDATA
    comspec: str  # %SystemRoot%\System32\cmd.exe: in the child's env (pnpm runs scripts through it), never top level
    system_root: str

    def program(self, tool: str) -> list[str]:
        return {"python": [self.python], "node": [self.node], "git": [self.git], "pnpm": list(self.pnpm)}[tool]

    def folders(self) -> list[str]:
        """The PATH the child gets: each tool's own folder, then System32 (taskkill, cmd for pnpm's scripts)."""
        found = [ntpath.dirname(p) for p in (self.node, *self.pnpm, self.git, self.python)]
        found += [ntpath.join(self.system_root, "System32"), self.system_root]
        out: list[str] = []
        for folder in found:
            if folder and folder.lower() not in (f.lower() for f in out):
                out.append(folder)
        return out


def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def _inside(path: str, root: str) -> bool:
    p, r = _norm(path), _norm(root).rstrip("\\")
    return p == r or p.startswith(r + "\\")


def outside_worktrees(path: str, worktrees: str) -> bool:
    """Absolute, and in no worktree: not under the launcher's worktrees root, nor any repo's .claude\\worktrees."""
    if not isinstance(path, str) or not ntpath.isabs(path) or "\0" in path or path.startswith("\\\\"):
        return False
    parts = [s.lower() for s in _norm(path).split("\\")]
    nested = any(a == ".claude" and b == "worktrees" for a, b in zip(parts, parts[1:]))
    return not nested and not _inside(path, worktrees)


def top_level_ok(path: str, worktrees: str) -> bool:
    """A program the collector may start: an absolute .exe outside every worktree, never a script or a shell."""
    name = ntpath.basename(path).lower()
    return outside_worktrees(path, worktrees) and name.endswith(".exe") and name not in REFUSED_NAMES \
        and not name.endswith(REFUSED_SUFFIXES)


def path_folders(env: Mapping, worktrees: str) -> list[str]:
    """The PATH entries a tool may be found in: absolute, no '.', no worktree (the child never sees this list)."""
    raw = env.get("PATH") or env.get("Path") or ""
    return [f for f in raw.split(";") if f and f not in (".", "..") and outside_worktrees(f, worktrees)]


def find_toolchain(dashboard: Path, env: Mapping, worktrees: Path, *, isfile: Callable[[str], bool] = os.path.isfile,
                   isdir: Callable[[str], bool] = os.path.isdir,
                   listdir: Callable[[str], list] = os.listdir, need_store: bool = True,
                   need_browsers: bool = True) -> Toolchain:
    """Resolve every program the checks start, or raise ToolchainError. Pure apart from the injected file checks.
    C2b: `need_store` / `need_browsers` (keyword-only; both required by default, as the stage-end checks need them): a
    saved job whose commands run neither pnpm nor node needs neither, and one not needed is not checked at all (its
    Toolchain field is "", and build_env then leaves PLAYWRIGHT_BROWSERS_PATH out)."""
    roots = str(worktrees)
    python = ntpath.join(str(dashboard), ".venv", "Scripts", "python.exe")
    if not top_level_ok(python, roots) or not isfile(python):
        raise ToolchainError("no python", "The dashboard's .venv python was not found.")
    folders = path_folders(env, roots)

    def find(name: str) -> str | None:
        for folder in folders:
            candidate = ntpath.join(folder, name)
            if isfile(candidate):
                return candidate
        return None

    node, git = find("node.exe"), find("git.exe")
    if node is None or not top_level_ok(node, roots):
        raise ToolchainError("no node", "node.exe was not found on PATH outside any worktree.")
    if git is None or not top_level_ok(git, roots):
        raise ToolchainError("no git", "git.exe was not found on PATH outside any worktree.")
    pnpm = _find_pnpm(folders, roots, node, isfile)
    system_root = env.get("SystemRoot") or env.get("SYSTEMROOT") or ""
    comspec = ntpath.join(system_root, "System32", "cmd.exe") if system_root else ""
    if not system_root or not outside_worktrees(system_root, roots) or not isfile(comspec):
        raise ToolchainError("no comspec", "The Windows folder (SystemRoot) was not found.")
    local = env.get("LOCALAPPDATA") or ""
    if (need_store or need_browsers) and (not local or not outside_worktrees(local, roots)):
        raise ToolchainError("no store", "LOCALAPPDATA is not set, so the pnpm store can't be found.")
    store_root = browsers = ""
    if need_store:
        store_root = ntpath.join(local, "pnpm", "store")
        stores = sorted((n for n in (listdir(store_root) if isdir(store_root) else []) if re.fullmatch(r"v\d{1,3}", n)),
                        key=lambda n: int(n[1:]))
        if not stores:
            raise ToolchainError("no store", "The pnpm store is missing: run pnpm install in the dashboard's frontend "
                                             "once.")
    if need_browsers:
        browsers = ntpath.join(local, "ms-playwright")
        if not isdir(browsers) or not any(n.startswith("chromium") for n in listdir(browsers)):
            raise ToolchainError("no browsers", "The Playwright browsers are missing: run pnpm exec playwright install "
                                                "chromium in the dashboard's frontend, from a normal terminal.")
    return Toolchain(python, node, git, pnpm, store_root, browsers, comspec, system_root)  # a vN in it: the store exists


def _find_pnpm(folders: list[str], roots: str, node: str, isfile) -> tuple:
    """pnpm.exe when it is the real program; a shim (an .exe with a .shim beside it, a .cmd, a .ps1 or an extensionless
    script) runs as `node <abs pnpm.cjs>` when the package sits beside it; anything else is refused."""
    for folder in folders:
        exe = ntpath.join(folder, "pnpm.exe")
        if isfile(exe) and not isfile(ntpath.join(folder, "pnpm.shim")):
            if top_level_ok(exe, roots):
                return (exe,)
            raise ToolchainError("no pnpm", "pnpm.exe is in a worktree or not a program.")
        if any(isfile(ntpath.join(folder, n)) for n in ("pnpm.exe", "pnpm.cmd", "pnpm.ps1", "pnpm")):
            for rel in (("node_modules", "pnpm", "bin", "pnpm.cjs"), ("..", "node_modules", "pnpm", "bin", "pnpm.cjs")):
                cjs = ntpath.normpath(ntpath.join(folder, *rel))
                if isfile(cjs) and outside_worktrees(cjs, roots):
                    return (node, cjs)
            raise ToolchainError("no pnpm", "pnpm is a shim whose pnpm.cjs was not found.")
    raise ToolchainError("no pnpm", "pnpm was not found on PATH outside any worktree.")


def resolve_argv(command: Command, tools: Toolchain) -> list[str]:
    return [*tools.program(command.argv[0]),
            *(tools.pnpm_store if a == "{pnpm_store}" else a for a in command.argv[1:])]


def check_resolved(argv: list[str], tools: Toolchain, worktrees: str) -> None:
    """The launcher's own check of a resolved argv right before the spawn (H6's check_argv)."""
    programs = {tools.python, tools.node, tools.git, tools.pnpm[0]}
    if not argv or argv[0] not in programs or not top_level_ok(argv[0], worktrees):
        raise ToolchainError("argv refused", "A command does not start an allowed program.")
    if len(tools.pnpm) == 2 and argv[0] == tools.node and len(argv) > 1 and argv[1] == tools.pnpm[1]:
        rest = argv[2:]
    else:
        rest = argv[1:]
    if any(refused_arg(a) for a in rest):
        raise ToolchainError("argv refused", "A command has an argument the launcher refuses.")


def display(text: str, env: Mapping, privacy: str) -> str:
    """A path for the summary: as is at privacy off; under semi and full the user's folders are named by variable."""
    if privacy == "off":
        return text
    for var in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"):  # the longest first (both sit under USERPROFILE)
        value = env.get(var)
        if value and len(value) > 3:
            text = re.sub(re.escape(value.rstrip("\\")), f"%{var}%", text, flags=re.IGNORECASE)
    return text


# --- the environment (H4) ----------------------------------------------------------------------------------------------------
ENV_KEYS = frozenset({"PATH", "SYSTEMROOT", "WINDIR", "ComSpec", "PATHEXT", "SystemDrive", "USERPROFILE", "HOME", "TEMP",
                      "TMP", "LOCALAPPDATA", "APPDATA", "DASHBOARD_PYTHON", "PLAYWRIGHT_BROWSERS_PATH", "VITE_PORT",
                      "DEMO_PORT", "NoDefaultCurrentDirectoryInExePath", "CI", "USERNAME"})
CHILD_USERNAME = "mc-checks"  # fixed (never the user's): getpass.getuser() raises with no USERNAME at all
TEMP_DIRS = ("home", "temp", "local", "roaming")


def build_env(tools: Toolchain, temp: Path, slot: int) -> dict:
    """The child's environment, NEW (nothing inherited): the allowlist above and nothing else. The home, temp and app-data
    folders are the run's own temp folder (deleted at its end), so no user config or token file is in reach by variable."""
    home = str(temp / "home")
    drive = ntpath.splitdrive(tools.system_root)[0] or "C:"
    env = {
        "PATH": ";".join(tools.folders()), "SYSTEMROOT": tools.system_root, "WINDIR": tools.system_root,
        "ComSpec": tools.comspec, "PATHEXT": ".COM;.EXE;.BAT;.CMD", "SystemDrive": drive,
        "USERPROFILE": home, "HOME": home, "TEMP": str(temp / "temp"), "TMP": str(temp / "temp"),
        "LOCALAPPDATA": str(temp / "local"), "APPDATA": str(temp / "roaming"),
        "DASHBOARD_PYTHON": tools.python, "PLAYWRIGHT_BROWSERS_PATH": tools.browsers,
        "VITE_PORT": str(VITE_BASE + slot), "DEMO_PORT": str(DEMO_BASE + slot),
        "NoDefaultCurrentDirectoryInExePath": "1", "CI": "1", "USERNAME": CHILD_USERNAME,
    }
    if not tools.browsers:  # C2b: a toolchain found without the browsers (a job that runs neither pnpm nor node)
        del env["PLAYWRIGHT_BROWSERS_PATH"]
    assert set(env) == (ENV_KEYS if tools.browsers else ENV_KEYS - {"PLAYWRIGHT_BROWSERS_PATH"})
    return env


# --- the slot (L14) ----------------------------------------------------------------------------------------------------------
def ports_of(slot: int) -> tuple[int, int]:
    return VITE_BASE + slot, DEMO_BASE + slot


def port_free(port: int) -> bool:
    """Nothing listens on 127.0.0.1 or ::1 at `port`, and it can be bound there (exclusively, so a wildcard listener
    counts too). Never raises."""
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex((host, port)) == 0:
                    return False
        except OSError:
            pass
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind((host, port))
        except OSError as error:
            if family == socket.AF_INET6 and getattr(error, "errno", None) in (10047, 10049, 97, 99):
                continue  # no IPv6 loopback on this machine: nothing can listen there either
            return False
    return True


def pick_slot(held: set, free: Callable[[int], bool], prefer: int | None = None) -> int | None:
    """A slot no live launch holds whose Vite and demo ports are both free (the preferred one first)."""
    order = ([prefer] if prefer in SLOTS else []) + [s for s in SLOTS if s != prefer]
    for slot in order:
        if slot not in held and all(free(p) for p in ports_of(slot)):
            return slot
    return None


# --- the counts (bounded parsers over the output tail) -----------------------------------------------------------------------
ANSI_RX = re.compile(r"\x1b\[[0-9;?]{0,20}[ -/]{0,3}[@-~]")
# re.ASCII: \d is 0-9 only (int() would read other scripts' digits too)
PYTEST_ITEM_RX = re.compile(r"\b(\d{1,7}) (passed|failed|skipped|errors?|xfailed|xpassed)\b", re.ASCII)
PYTEST_LINE_RX = re.compile(r"\bin \d{1,6}(?:\.\d{1,3})?s\b", re.ASCII)
VITEST_LINE_RX = re.compile(r"^\s{0,12}Tests\s{1,12}(.{1,200})$", re.ASCII)
VITEST_ITEM_RX = re.compile(r"\b(\d{1,7}) (passed|failed|skipped|todo)\b", re.ASCII)
PLAYWRIGHT_LINE_RX = re.compile(r"^\s{0,12}(\d{1,7}) (passed|failed|flaky|skipped|did not run)\b", re.ASCII)
E2E_WINDOW = 300  # how far back from the last summary line the block is read (each failed or flaky test is listed)


def tail_lines(tail: bytes) -> list[str]:
    text = tail.decode("utf-8", "replace").replace("\r", "\n")
    return [ANSI_RX.sub("", line)[:MAX_LINE] for line in text.split("\n")]


def parse_counts(check: str, tail: bytes) -> dict:
    """{metric: count} from the LAST summary line of a check's output tail (the run's own output: the code under test
    may print anything). Empty when no summary line was found."""
    lines = tail_lines(tail)
    if check == "pytest":
        for line in reversed(lines):
            items = PYTEST_ITEM_RX.findall(line)
            if items and PYTEST_LINE_RX.search(line) and any(k in ("passed", "failed") for _, k in items):
                found = {}
                for n, kind in items:
                    key = "errors" if kind.startswith("error") else kind
                    if key in ("passed", "failed", "skipped", "errors"):
                        found[f"pytest_{key}"] = min(int(n), 10 ** 7)
                return found
        return {}
    if check == "verify":
        for line in reversed(lines):
            m = VITEST_LINE_RX.match(line)
            if m and VITEST_ITEM_RX.search(m.group(1)):
                return {f"vitest_{k}": min(int(n), 10 ** 7) for n, k in VITEST_ITEM_RX.findall(m.group(1))
                        if k in ("passed", "failed", "skipped")}
        return {}
    if check == "e2e":
        found: dict = {}
        last = None
        for i, line in enumerate(lines):
            if PLAYWRIGHT_LINE_RX.match(line):
                last = i
        if last is None:
            return {}
        start = last
        while start > 0 and last - start < E2E_WINDOW and (PLAYWRIGHT_LINE_RX.match(lines[start - 1]) or
                                                            not lines[start - 1].strip() or lines[start - 1][:1].isspace()):
            start -= 1
        for line in lines[start:last + 1]:
            m = PLAYWRIGHT_LINE_RX.match(line)
            if m and m.group(2) in ("passed", "failed", "flaky", "skipped"):
                found[f"e2e_{m.group(2)}"] = min(int(m.group(1)), 10 ** 7)
        return found
    return {}


def read_tail(path: Path) -> bytes:
    """The last TAIL_BYTES of a file (never more is read)."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            return handle.read(TAIL_BYTES)
    except OSError:
        return b""
