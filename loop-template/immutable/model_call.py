"""The only way the eval calls a model (frozen with the grader; plan §5.2, C0 (a)).

- Fixed flags: `claude -p --model <m> --output-format json --setting-sources project --no-session-persistence
  --strict-mcp-config --permission-mode dontAsk`, plus `--max-turns 1 --tools ""` for a task with no tools (this
  template's toy task, and the calendar scheduler). A task that needs tools names them; `bypassPermissions` is never used.
- The prompt goes on stdin. From the CLI's JSON only numbers and names are read (`total_cost_usd`, `duration_ms`,
  `num_turns`, `is_error`, `subtype`, the count of `permission_denials`), and `result` is handed to the grader in memory.
  Nothing here ever prints `result` or the prompt.
- Every call's `total_cost_usd` is added up in a `Ledger`; the eval writes the total into its file.
- `is_error`, a subtype other than `success`, a non-zero exit, a timeout or JSON in another shape is a `ModelCallError`
  (the eval then exits non-zero, which the runner counts as a crash, not a reject).
- A timeout ends the CLI and everything it started by its pid (taskkill /T), never by image name.
- The fake model (`MC_LOOP_FAKE_MODEL=1`) is honoured only under pytest (`PYTEST_CURRENT_TEST` set too). The collector's
  model environment is an allowlist that carries neither variable, so a real loop always calls the real CLI.

Standard library only: this file runs from the grader export, outside the dashboard.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

FIXED_FLAGS = ("--output-format", "json", "--setting-sources", "project", "--no-session-persistence",
               "--strict-mcp-config", "--permission-mode", "dontAsk")
REFUSED_MODES = ("bypassPermissions",)
MODEL_RX = re.compile(r"(?:claude-[a-z0-9.-]{1,60}|haiku|sonnet|opus)")
TOOL_RX = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
ALLOWED_RULE_RX = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\((?:(?![()\"',])[\x20-\x7e]){1,200}\)")
MAX_COST_PER_CALL = 50.0
MAX_PROMPT_CHARS = 400_000
MAX_CONTEXT_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
FAKE_ENV = "MC_LOOP_FAKE_MODEL"
DEFAULT_TIMEOUT_S = 120.0


class ModelCallError(RuntimeError):
    """A model call that failed; the message never quotes the prompt or the result."""


@dataclass(frozen=True)
class CallResult:
    result: str
    cost_usd: float
    duration_ms: int
    num_turns: int
    denials: int


class Ledger:
    """Adds up the cost of every call (thread-safe: items run 3 at a time)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.total_cost_usd = 0.0
        self.calls = 0
        self.denials = 0

    def add(self, result: CallResult) -> None:
        with self._lock:
            self.total_cost_usd += result.cost_usd
            self.calls += 1
            self.denials += result.denials


def build_argv(cli: str, model: str, *, tools: tuple[str, ...] | None = None, allowed_tools: tuple[str, ...] = (),
               max_turns: int = 1) -> list[str]:
    """The CLI's argument list: `-p --model <m>`, the fixed flags, then the turn limit and the tools. tools=None means no
    tools at all (`--tools ""`)."""
    if not isinstance(model, str) or not MODEL_RX.fullmatch(model):
        raise ModelCallError("The model is not a model id.")
    if type(max_turns) is not int or not 1 <= max_turns <= 50:
        raise ModelCallError("max_turns is not a number from 1 to 50.")
    argv = [cli, "-p", "--model", model, *FIXED_FLAGS, "--max-turns", str(max_turns)]
    if tools is None:
        if allowed_tools:
            raise ModelCallError("Allow rules need tools.")
        argv += ["--tools", ""]
    else:
        if not tools or any(not TOOL_RX.fullmatch(t) for t in tools):
            raise ModelCallError("The tools are not tool names.")
        if any(not ALLOWED_RULE_RX.fullmatch(r) for r in allowed_tools):
            raise ModelCallError("An allow rule is not a scoped rule.")
        argv += ["--tools", ",".join(tools)]
        if allowed_tools:
            argv += ["--allowed-tools", *allowed_tools]
    if any(mode in argv for mode in REFUSED_MODES):
        raise ModelCallError("bypassPermissions is never used.")
    return argv


def _number(value, lo, hi) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and lo <= value <= hi


def parse_cli_json(raw: bytes) -> CallResult:
    """Reads only the allowlisted fields of the CLI's `--output-format json` result."""
    if len(raw) > MAX_OUTPUT_BYTES:
        raise ModelCallError("The CLI's output is too large.")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ModelCallError("The CLI's output is not JSON.") from None
    if not isinstance(doc, dict):
        raise ModelCallError("The CLI's output is not an object.")
    if doc.get("is_error") is not False or doc.get("subtype") != "success":
        raise ModelCallError("The CLI reported an error.")
    cost = doc.get("total_cost_usd")
    if not _number(cost, 0, MAX_COST_PER_CALL):
        raise ModelCallError("The CLI's cost is missing or out of range.")
    duration = doc.get("duration_ms", 0)
    turns = doc.get("num_turns", 0)
    denials = doc.get("permission_denials", [])
    if not _number(duration, 0, 10**9) or not _number(turns, 0, 10**6) or not isinstance(denials, list):
        raise ModelCallError("The CLI's numbers are out of range.")
    result = doc.get("result")
    if not isinstance(result, str):
        raise ModelCallError("The CLI's result is not text.")
    return CallResult(result, float(cost), int(duration), int(turns), len(denials))


def fake_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return env.get(FAKE_ENV) == "1" and bool(env.get("PYTEST_CURRENT_TEST"))


def _kill_tree(proc: subprocess.Popen) -> None:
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


def run_cli(argv: list[str], prompt: str, *, cwd: str, timeout: float) -> tuple[int, bytes]:
    """Runs the CLI with the prompt on stdin; stdout goes to a temp file (a pipe held by a grandchild could hang the wait).
    Returns (exit code, stdout). A timeout kills the tree and raises."""
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            proc.communicate(prompt.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            raise ModelCallError("The model call took too long and was stopped.") from None
        out.seek(0)
        return proc.returncode, out.read(MAX_OUTPUT_BYTES + 1)


def find_cli(given: str | None, cwd: str) -> str:
    """The CLI to run: `given` (must be an absolute path to a file), else `claude` on PATH. Review R5: Windows'
    executable search may look in the current folder first, so a CLI found in the working folder is refused."""
    if given is not None:
        if not os.path.isabs(given) or not os.path.isfile(given):
            raise ModelCallError("The given Claude CLI is not an absolute path to a file.")
        return given
    found = shutil.which("claude")
    if found is None:
        raise ModelCallError("The Claude CLI was not found.")
    folder = os.path.normcase(os.path.dirname(os.path.abspath(found)))
    if folder in (os.path.normcase(os.path.abspath(cwd)), os.path.normcase(os.getcwd())):
        raise ModelCallError("The Claude CLI found is in the working folder; pass its absolute path.")
    return found


EXPORT_ROOT = Path(__file__).resolve().parent.parent  # the export (or loop repo) holding loop.json and immutable/


def _same_or_inside(path: str, folder: str) -> bool:
    here = os.path.normcase(os.path.realpath(path))
    top = os.path.normcase(os.path.realpath(folder))
    return here == top or here.startswith(top.rstrip("\\/") + os.sep)


def check_cwd(cwd: str, harness=None) -> None:
    """Review L1 (C4 fix round): the CLI loads project settings (`--setting-sources project`) from its working folder
    upward, so a working folder inside the candidate's harness or inside the grader's export would let files there steer
    the model. The runner (C5b) passes a separate, fixed working folder; anything inside either is refused."""
    if _same_or_inside(cwd, str(EXPORT_ROOT)):
        raise ModelCallError("The working folder is inside the grader's export; use a separate working folder.")
    if harness is not None and _same_or_inside(cwd, str(harness)):
        raise ModelCallError("The working folder is inside the harness; use a separate working folder.")


def call(prompt: str, *, model: str, ledger: Ledger, cwd: str | None = None, timeout: float = DEFAULT_TIMEOUT_S,
         tools: tuple[str, ...] | None = None, allowed_tools: tuple[str, ...] = (), max_turns: int = 1,
         runner=None, cli: str | None = None, harness=None) -> str:
    """One model call. Returns the model's text to the grader (never printed) and adds its cost to `ledger`. `cli` is
    the absolute path of the Claude CLI (the runner passes launcher.find_cli's answer); without it, PATH is searched.
    The working folder may not be inside the export or inside `harness` (check_cwd)."""
    if not isinstance(prompt, str) or not prompt or len(prompt) > MAX_PROMPT_CHARS:
        raise ModelCallError("The prompt is empty or too long.")
    cwd = cwd or os.getcwd()
    check_cwd(cwd, harness)
    if fake_enabled():
        cli = "claude-fake"
        runner = runner or fake_cli
    else:
        cli = find_cli(cli, cwd)
        runner = runner or run_cli
    argv = build_argv(cli, model, tools=tools, allowed_tools=allowed_tools, max_turns=max_turns)
    code, out = runner(argv, prompt, cwd=cwd, timeout=timeout)
    if code != 0:
        raise ModelCallError("The CLI exited with an error.")
    result = parse_cli_json(out)
    ledger.add(result)
    return result.result


def build_context(harness_dir: Path) -> str:
    """The harness as the model's context: every Markdown file of harness/ (skills/ included), sorted by path, each under
    a `## file: <path>` line. Never `.claude/skills` (the launcher's ceiling denies it). Links are refused."""
    root = Path(harness_dir)
    if not root.is_dir() or root.is_symlink() or root.is_junction():
        raise ModelCallError("The harness folder is missing.")
    found: list[tuple[str, Path]] = []
    stack = [root]
    while stack:  # a walk that refuses a link or junction BEFORE descending (rglob could follow a junction)
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    raise ModelCallError("The harness holds a link.")
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    found.append((Path(entry.path).relative_to(root).as_posix(), Path(entry.path)))
    parts = []
    total = 0
    for rel, path in sorted(found):
        if path.suffix.lower() != ".md" or rel.split("/", 1)[0] == ".claude":
            continue
        data = path.read_bytes()
        total += len(data)
        if total > MAX_CONTEXT_BYTES:
            raise ModelCallError("The harness is too large to send.")
        parts.append(f"## file: {rel}\n{data.decode('utf-8', 'replace').strip()}\n")
    return "\n".join(parts)


# --- the fake model (tests only) ------------------------------------------------------------------------------------------
OPS = {"add": lambda a, b: a + b, "sub": lambda a, b: a - b, "mul": lambda a, b: a * b}
QUESTION_RX = re.compile(r"QUESTION: (-?\d+) (add|sub|mul) (-?\d+)")


def fake_answer(prompt: str) -> str:
    """The toy task's fake model: it gets an operation right only when the harness has a line `rule: <op>` for it, else
    it adds (a wrong number for sub and mul). `rule: words` makes it answer in words (a failed hard check)."""
    found = QUESTION_RX.findall(prompt)
    if not found:
        return "I do not know."
    a, op, b = int(found[-1][0]), found[-1][1], int(found[-1][2])  # the last one: the eval puts the question last
    rules = {r.lower() for r in re.findall(r"^rule: ([a-z]+)\s*$", prompt, flags=re.MULTILINE | re.IGNORECASE)}
    if "words" in rules:
        return "a number"
    return str(OPS[op](a, b) if op in rules else a + b)


def fake_cli(argv: list[str], prompt: str, *, cwd: str, timeout: float) -> tuple[int, bytes]:
    if not fake_enabled():
        raise ModelCallError("The fake model is for tests only.")
    doc = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": 5, "num_turns": 1,
           "total_cost_usd": 0.0001, "permission_denials": [], "result": fake_answer(prompt),
           "usage": {"input_tokens": len(prompt) // 4, "output_tokens": 3}}
    return 0, json.dumps(doc).encode("utf-8")
