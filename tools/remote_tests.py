#!/usr/bin/env python
"""Remote test runner (stage 5.2 RT): send a commit to the spare PC over ssh, run the tests there, bring back numbers.

Usage (from the repository root; the host alias is set up in docs/test-runner-setup.md):

    .venv\\Scripts\\python tools\\remote_tests.py sync v2-frontend      # that commit's tracked tree, nothing else
    .venv\\Scripts\\python tools\\remote_tests.py setup                 # the venv and node_modules there, when changed
    .venv\\Scripts\\python tools\\remote_tests.py pytest                # the full suite there (-n = its CPU count)
    .venv\\Scripts\\python tools\\remote_tests.py pytest -- tests/test_errors.py
    .venv\\Scripts\\python tools\\remote_tests.py mutants --shard 2/2 --save shard2.json -- --prefix "d3:"
    .venv\\Scripts\\python tools\\remote_tests.py status
    .venv\\Scripts\\python tools\\remote_tests.py fetch [--wait] [--tail 40] [--save shard2.json]
    .venv\\Scripts\\python tools\\remote_tests.py fetch --run mutants-20261204-101500 [--tail 40]   # an older run's log
    .venv\\Scripts\\python tools\\remote_tests.py stop --run mutants-20261204-101500    # 5.3 E4: end the run going there

How it works:
  * One file, two sides. This side builds commands; the other side is this same file, copied to the spare PC as
    `<root>-state\\agent.py` (reinstalled by itself whenever its hash differs from this file's) and run there with
    the spare PC's own Python (stdlib only). Every request travels as one JSON object on the ssh session's stdin, so
    the only text the remote `cmd` parses is `python "<agent path>" <verb>`: no test ids or arguments in a shell line.
  * sync: `git bundle` of exactly the named commit (incremental from the spare PC's commit when this checkout has it),
    made in a throw-away bare repo that borrows this repo's objects (so this repo gets no new ref), copied with scp,
    fetched there, then a forced detached checkout of that commit and `git clean -fdx` (keeping .venv and
    frontend/node_modules). Never GitHub, never the working tree, never untracked or ignored files. Refused: an
    unknown commit, HEAD while tracked files have uncommitted changes, and a commit tracking a personal file.
  * setup, pytest and mutants are runs: one at a time (a lock file there; a second run is refused while the first is
    alive), each started as a detached process that breaks away from the ssh session's job object, so a dropped ssh
    session does not kill it (a Scheduled Task would need the runner account's password stored, or a signed-in user).
    Its output goes to a log file there; the run parses it into counts and failing ids when it ends. 5.2 FF: each run
    has its own log (`logs\\<kind>-<start>.log`, the newest 10 kept; `run.log` is the current one), which `status`
    lists and `fetch --run NAME` reads back. By default this
    side waits and polls every few seconds; with --detach it returns at once and `fetch` brings the result later.
  * 5.2 RW: run ONE mirror per spare-PC run: either `remote_tests.py watch` or `run_watch.py --remote`, never both
    (they would write the same file). A run that ended in an error keeps its file, so a restarted watcher fires on it
    again, until `fetch` brings the result.
  * 5.2 RW: a --detach start checks itself: it watches the run for 90 s and, when the run already stopped in an
    error, prints the result with the log's last lines and exits nonzero. `watch` mirrors a detached run into a
    local progress file of the one contract (tools/run_progress.py, suite "remote") until it ends, so
    tools/run_watch.py sees it; a run that ended in an error keeps its file until `fetch` brings the result. The
    progress code is imported only on this side: the spare PC's copy of this file stays stdlib only.
  * Only counts, the exit code and failing test ids come back (CLAUDE.md section 3). `--tail N` shows the log's last
    N lines when asked.
  * The remote runs set MC_TEST_RECORD=0, and this side never writes `.mc/test-runs.jsonl`: the dashboard's
    test-health card keeps counting only this PC's planner runs.
  * ssh and scp always run with BatchMode=yes (never a password prompt) and a connect timeout; the key files are
    never read here (ssh uses them itself).

5.3 E4: `stop --run NAME` ends the run going there (NAME as `status` lists its log, with or without .log). The spare
PC refuses taskkill to a session, so the worker itself ends the run: it starts each command in a Windows job object of
its own (suspended, put in the job, then resumed, so everything the run starts is in the job), the stop request writes
`<state>\\stop.json` with the run's token, and the worker, which looks for it every STOP_POLL_S, terminates the job: the
whole process tree, the supported way. The result says "stopped" (exit 17 here). A timeout ends the run the same way.

Exit codes: a run passes the remote's real exit code back (pytest: 0 passed, 1 failed, 2 interrupted or a collection
error, 3 internal error, 4 usage error, 5 no tests; mutation_check: 0, 1, 2). This tool's own:
  10 timeout (the run went past --timeout and was stopped), 11 ssh refused (the host answered but refused the key or
  the connection), 12 host unreachable (no answer), 13 busy (a run is going), 14 commit refused (unknown, uncommitted
  changes, a personal file), 15 remote error (setup needed or failed, the agent failed), 16 still running (fetch),
  17 stopped (5.3 E4: `stop` ended the run, or the run's result says it was stopped).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "spare-pc"
DEFAULT_ROOT = "C:\\mc-runner"
DEFAULT_REMOTE_PYTHON = "python"
CONNECT_TIMEOUT_S = 10
CALL_TIMEOUT_S = 300  # one ssh or scp call (a sync copies a bundle; everything else answers in seconds)
POLL_S = 10.0
POLL_RETRIES = 3  # unanswered polls in a row before --wait gives up (the run goes on there)
SELF_CHECK_S, SELF_CHECK_POLL_S = 90, 15  # 5.2 RW: a detached start watches its run this long, asking this often
SELF_CHECK_MAX_S, SELF_CHECK_CALL_S = 120, 20  # ... never longer than this in all (each ask waits at most CALL_S)
SELF_CHECK_TAIL = 20  # ... and shows this many log lines when the run already stopped in an error
MIRROR_GIVE_UP_MISSES = 180  # 5.2 RW: unanswered polls in a row (about 30 min) before `watch` stops mirroring
DEFAULT_TIMEOUT_MIN = {"setup": 30, "pytest": 120, "mutants": 16 * 60}  # RTx: the suite took 51-59 min there, a share of mutants hours
MAX_FAILED_IDS = 50
MAX_TAIL = 400
JSON_MARK = "RT-JSON "
MUTANTS_BASELINE_TIMEOUT_S = 4 * 3600  # mutation_check's first pass there (the tool's own default is 7200 s)
MUTANTS_RUN_TIMEOUT_S = 900  # one pytest run of one mutant there (the tool's own default is 300 s)
MACHINE_MARK = "machine_dependent"  # RTx: pytest.ini's marker for tests that cannot pass on the spare PC
AGENT_STALE = 90  # the agent's exit code when its hash differs from the one this side sent

EXIT_TIMEOUT, EXIT_REFUSED, EXIT_UNREACHABLE, EXIT_BUSY = 10, 11, 12, 13
EXIT_COMMIT_REFUSED, EXIT_REMOTE_ERROR, EXIT_RUNNING = 14, 15, 16
EXIT_STOPPED = 17  # 5.3 E4
STOP_FILE = "stop.json"  # 5.3 E4: a stop request for the run going there, {"token", "run", "asked"}
STOP_POLL_S = 2.0  # the worker looks for a stop request this often
STOP_WAIT_S = 60.0  # `stop` waits this long there for the run to end before it answers "stopping"

# CLAUDE.md section 8: files that hold the user's own data. A commit that tracks one is never sent
# (tests/test_remote_tests_rt.py pins this list). Matched by file name, case-insensitively, anywhere in the tree;
# a name with ".tsafe-" after it is the T-SAFE guard's copy of it (tests/conftest.py).
PERSONAL_NAMES = frozenset({
    "deadlines.txt", "deadlines_archive.txt", "gcp-key.json", "dashboard-settings.json", "dashboard-layouts.json",
    "calendar.ics", "rules.toml", "audit.jsonl", "pipeline.log", "app-secret", "ingest-token",
    "desk-key",  # 5.2 FX2 (D9 S-L3): the desk's pairing secret (5.2 CM), beside app-secret and ingest-token
})
# 5.2 FX2 (D9 S-L3): "<name>.tmp" and "<name>.<tag>.tmp" are a secret writer's temp copies of <name>
# (core/agents/desk.py writes desk-key.<hex>.tmp, core/agents/channel.py app-secret.tmp and ingest-token.tmp), so
# personal_files counts them as <name>. core/deadlines.py's own temp copies (tempfile.mkstemp with these
# prefixes and ".tmp") hold the same lines, so they count as the deadlines file too (FX2 review).
PERSONAL_TEMP_PREFIXES = (".deadlines-", ".deadlines-bak-")
PERSONAL_TEMP_OF = "deadlines.txt"
PERSONAL_SUFFIXES = (".key",)
PERSONAL_DIRS = (("data", "private"), ("ccd-session-secrets",))

# characters the remote cmd would act on even inside double quotes, or that break the quoting itself
CMD_UNSAFE = re.compile(r'["%!\r\n\x00]')
CMD_PLAIN = re.compile(r"^[A-Za-z0-9_\-.:\\/=,+@]+$")
WINDOWS_ABS = re.compile(r"^[A-Za-z]:\\")


class ToolError(Exception):
    """A refusal or failure with its exit code and one plain line."""

    def __init__(self, code: int, line: str):
        super().__init__(line)
        self.code = code
        self.line = line


# ----------------------------------------------------------------------------------------------- quoting


def cmd_quote(arg: str) -> str:
    """One argument for a line the remote `cmd` runs and a C runtime program then splits. Plain words stay as they
    are; anything else goes in double quotes, with the backslashes before the closing quote doubled (C runtime rule).
    `"`, `%`, `!` and line breaks are refused: cmd expands or ends on them even inside quotes."""
    if CMD_UNSAFE.search(arg):
        raise ToolError(EXIT_REMOTE_ERROR, f"refusing a remote argument with a quote, %, ! or line break: {arg!r}")
    if arg and CMD_PLAIN.match(arg):
        return arg
    trailing = len(arg) - len(arg.rstrip("\\"))
    return '"' + arg + "\\" * trailing + '"'


def cmd_line(argv: list[str]) -> str:
    """The whole line. cmd /c drops the first and last quote of a line that starts with one, so such a line gets one
    more pair around it (cmd then removes exactly that pair)."""
    line = " ".join(cmd_quote(a) for a in argv)
    return f'"{line}"' if line.startswith('"') else line


def check_remote_path(path: str, what: str) -> str:
    if not WINDOWS_ABS.match(path) or CMD_UNSAFE.search(path) or ".." in re.split(r"[\\/]", path):
        raise ToolError(EXIT_REMOTE_ERROR, f"{what} must be an absolute Windows path without quotes, % or !: {path!r}")
    return path.rstrip("\\")


def scp_path(path: str) -> str:
    """A Windows path as scp's remote side takes it (forward slashes, drive kept: C:/runner/...)."""
    return path.replace("\\", "/")


# ----------------------------------------------------------------------------------------------- ssh plumbing


class Runner:
    """Starts ssh, scp and git. Tests replace it with a fake that records the command lines."""

    def run(self, argv: list[str], *, timeout: float, input_text: str | None = None,
            cwd: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(argv, input=input_text, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, cwd=cwd,
                              stdin=None if input_text is not None else subprocess.DEVNULL)


def ssh_options() -> list[str]:
    return ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT_S}", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4"]


REFUSED_TEXT = ("permission denied", "connection refused", "host key verification failed", "too many authentication")
UNREACHABLE_TEXT = ("timed out", "could not resolve", "no route to host", "network is unreachable",
                    "connection reset", "connection closed", "broken pipe")


def classify_ssh_failure(stderr: str) -> ToolError:
    """ssh and scp exit 255 (scp 1) on a connection failure; their stderr tells refused from unreachable. Only a
    fixed reason is shown, never ssh's own text."""
    text = stderr.lower()
    if any(t in text for t in REFUSED_TEXT):
        return ToolError(EXIT_REFUSED, "ssh refused: the spare PC answered but refused the key or the connection "
                                       "(check docs/test-runner-setup.md steps 6-9)")
    return ToolError(EXIT_UNREACHABLE, "host unreachable: no answer from the spare PC (is it on, awake and on the "
                                       "network or Tailscale?)")


class Remote:
    def __init__(self, host: str = DEFAULT_HOST, root: str = DEFAULT_ROOT, python: str = DEFAULT_REMOTE_PYTHON,
                 runner: Runner | None = None, agent_source: Path | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_.@-]+", host) or host.startswith("-"):
            raise ToolError(EXIT_REMOTE_ERROR, f"--host must be a plain host name or alias: {host!r}")
        self.host = host
        self.root = check_remote_path(root, "--root")
        self.state = self.root + "-state"
        self.python = python
        self.runner = runner or Runner()
        self.agent_source = agent_source or Path(__file__).resolve()
        self.agent_path = self.state + "\\agent.py"

    # -- raw calls
    def ssh(self, line: str, input_text: str | None = None, timeout: float = CALL_TIMEOUT_S) -> subprocess.CompletedProcess:
        argv = ["ssh", *ssh_options(), "-T", self.host, line]
        try:
            done = self.runner.run(argv, timeout=timeout, input_text=input_text)
        except subprocess.TimeoutExpired:
            raise ToolError(EXIT_UNREACHABLE, f"host unreachable: ssh got no answer in {timeout:g} s") from None
        except OSError:
            raise ToolError(EXIT_REMOTE_ERROR, "ssh could not be started (is OpenSSH installed here?)") from None
        if done.returncode == 255:
            raise classify_ssh_failure(done.stderr or "")
        return done

    def scp(self, source: str, target: str, cwd: str | None = None) -> None:
        argv = ["scp", "-q", *ssh_options(), source, target]
        try:
            done = self.runner.run(argv, timeout=CALL_TIMEOUT_S, cwd=cwd)
        except subprocess.TimeoutExpired:
            raise ToolError(EXIT_UNREACHABLE, f"host unreachable: scp got no answer in {CALL_TIMEOUT_S:g} s") from None
        if done.returncode != 0:
            text = (done.stderr or "").lower()
            if done.returncode == 255 or any(t in text for t in REFUSED_TEXT + UNREACHABLE_TEXT):
                raise classify_ssh_failure(done.stderr or "")
            raise ToolError(EXIT_REMOTE_ERROR, "scp failed to copy the file")

    def upload(self, local: Path, remote_path: str) -> None:
        """scp from the file's own folder with a bare name, so a local drive letter is never read as a host."""
        self.scp(local.name, f"{self.host}:{scp_path(remote_path)}", cwd=str(local.parent))

    def download(self, remote_path: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        self.scp(f"{self.host}:{scp_path(remote_path)}", local.name, cwd=str(local.parent))

    # -- the agent
    def agent_sha(self) -> str:
        return hashlib.sha256(self.agent_source.read_bytes()).hexdigest()

    def install_agent(self) -> None:
        self.ssh(f"if not exist {cmd_quote(self.state)} mkdir {cmd_quote(self.state)}")
        self.upload(self.agent_source, self.agent_path)

    def call(self, verb: str, request: dict | None = None, timeout: float = CALL_TIMEOUT_S) -> dict:
        """One agent request: JSON in on stdin, one RT-JSON line out. Reinstalls the agent once if it is missing or
        differs from this file."""
        body = json.dumps({**(request or {}), "agent_sha": self.agent_sha(), "repo": self.root, "state": self.state})
        line = cmd_line([self.python, self.agent_path, "agent", verb])
        for attempt in (1, 2):
            done = self.ssh(line, input_text=body, timeout=timeout)
            missing = done.returncode == 2 and "can't open file" in (done.stderr or "")
            if (done.returncode == AGENT_STALE or missing) and attempt == 1:
                self.install_agent()
                continue
            answer = parse_agent_output(done.stdout or "")
            if answer is None:
                raise ToolError(EXIT_REMOTE_ERROR, f"the agent on the spare PC gave no answer (exit {done.returncode})")
            if answer.get("error"):
                raise ToolError(int(answer.get("code", EXIT_REMOTE_ERROR)), str(answer["error"]))
            return answer
        raise ToolError(EXIT_REMOTE_ERROR, "the agent on the spare PC could not be installed")


def parse_agent_output(stdout: str) -> dict | None:
    for raw in reversed(stdout.splitlines()):
        if raw.startswith(JSON_MARK):
            try:
                value = json.loads(raw[len(JSON_MARK):])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


# ----------------------------------------------------------------------------------------------- local git


def git(runner: Runner, repo: Path, args: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    return runner.run(["git", "-C", str(repo), *args], timeout=timeout)


def personal_files(names: list[str]) -> list[str]:
    """The tracked paths that are personal files (CLAUDE.md section 8)."""
    found = []
    for name in names:
        parts = PurePosixPath(name).parts
        base = parts[-1].lower() if parts else ""
        lowered = tuple(p.lower() for p in parts[:-1])
        stem = base.split(".tsafe-")[0]
        if stem.endswith(".tmp"):  # (both spellings: the name alone, or the name and one tag)
            stem = next((c for c in (stem[:-4], stem[:-4].rsplit(".", 1)[0]) if c in PERSONAL_NAMES), stem)
            if stem.startswith(PERSONAL_TEMP_PREFIXES):  # (FX2 review: core/deadlines.py's own temp copies)
                stem = PERSONAL_TEMP_OF
        if (stem in PERSONAL_NAMES or base.endswith(PERSONAL_SUFFIXES)
                or any(lowered[k:k + len(d)] == d for d in PERSONAL_DIRS for k in range(len(lowered)))):
            found.append(name)
    return found


def resolve_commit(runner: Runner, repo: Path, commit: str) -> str:
    if commit.startswith("-"):
        raise ToolError(EXIT_COMMIT_REFUSED, f"refused: {commit!r} is not a commit name")
    done = git(runner, repo, ["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"])
    sha = (done.stdout or "").strip()
    if done.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", sha):
        raise ToolError(EXIT_COMMIT_REFUSED, f"refused: {commit!r} is not a commit this checkout knows")
    return sha


def check_commit(runner: Runner, repo: Path, sha: str) -> None:
    """Refuse HEAD while tracked files have uncommitted changes (they would not go over: only commits do), and a
    commit that tracks a personal file."""
    head = (git(runner, repo, ["rev-parse", "--verify", "--quiet", "HEAD"]).stdout or "").strip()
    if head == sha:
        status = git(runner, repo, ["status", "--porcelain", "--untracked-files=no"])
        if status.returncode != 0 or (status.stdout or "").strip():
            raise ToolError(EXIT_COMMIT_REFUSED, "refused: HEAD has uncommitted changes to tracked files; only the "
                                                 "commit would go over. Commit them, or name another commit.")
    listing = git(runner, repo, ["ls-tree", "-r", "-z", "--name-only", sha])
    if listing.returncode != 0:
        raise ToolError(EXIT_COMMIT_REFUSED, "refused: could not list the commit's files")
    personal = personal_files([n for n in (listing.stdout or "").split("\0") if n])
    if personal:
        raise ToolError(EXIT_COMMIT_REFUSED, f"refused: the commit tracks {len(personal)} personal file(s) "
                                             f"(CLAUDE.md section 8): {', '.join(personal[:5])}")


def make_bundle(runner: Runner, repo: Path, sha: str, base: str | None, out_dir: Path) -> tuple[Path, bool]:
    """A bundle holding exactly `sha` (as refs/heads/rt), made in a throw-away bare repo that borrows this repo's
    objects through alternates, so this repo gets no ref. Incremental from `base` when this checkout has it."""
    common = (git(runner, repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout or "").strip()
    if not common:
        raise ToolError(EXIT_REMOTE_ERROR, "could not find this repository's git folder")
    scratch = out_dir / "g"
    if runner.run(["git", "init", "--bare", "--quiet", str(scratch)], timeout=60).returncode != 0:
        raise ToolError(EXIT_REMOTE_ERROR, "could not make the bundle's scratch repository")
    (scratch / "objects" / "info").mkdir(parents=True, exist_ok=True)
    # bytes: git reads a "\r" from text mode's line end as part of the path
    (scratch / "objects" / "info" / "alternates").write_bytes((Path(common) / "objects").as_posix().encode() + b"\n")
    bare = ["git", "--git-dir", str(scratch)]
    if runner.run([*bare, "update-ref", "refs/heads/rt", sha], timeout=60).returncode != 0:
        raise ToolError(EXIT_REMOTE_ERROR, "could not name the commit in the scratch repository")
    incremental = bool(base) and base != sha and runner.run(
        [*bare, "merge-base", "--is-ancestor", base, sha], timeout=60).returncode == 0
    bundle = out_dir / "rt.bundle"
    revs = ["refs/heads/rt"] + ([f"^{base}"] if incremental else [])
    # the bundle carries every commit in `revs`, not only the tip's tree: a personal file committed once and deleted
    # later would still go over, so every file name any of those commits touched is checked too (-m: merges as well)
    history = runner.run([*bare, "log", "-m", "--no-renames", "--name-only", "-z", "--format=", *revs], timeout=600)
    if history.returncode != 0:
        raise ToolError(EXIT_COMMIT_REFUSED, "refused: could not list the files in the commit's history")
    personal = sorted(set(personal_files([n.strip("\n") for n in (history.stdout or "").split("\0") if n.strip()])))
    if personal:
        raise ToolError(EXIT_COMMIT_REFUSED, f"refused: the commit's history holds {len(personal)} personal file(s) "
                                             f"(CLAUDE.md section 8): {', '.join(personal[:5])}")
    if runner.run([*bare, "bundle", "create", "--quiet", str(bundle), *revs], timeout=600).returncode != 0:
        raise ToolError(EXIT_REMOTE_ERROR, "git bundle failed")
    return bundle, incremental


# ----------------------------------------------------------------------------------------------- local commands


def say(line: str) -> None:
    print(line, flush=True)


def cmd_sync(remote: Remote, commit: str, repo: Path = REPO) -> int:
    sha = resolve_commit(remote.runner, repo, commit)
    check_commit(remote.runner, repo, sha)
    status = remote.call("status")
    if status.get("run", {}).get("state") == "running":
        raise ToolError(EXIT_BUSY, "busy: a run is going on the spare PC; sync after it ends (fetch --wait)")
    base = status.get("commit")
    autocrlf = (git(remote.runner, repo, ["config", "--get", "core.autocrlf"]).stdout or "").strip() or None
    with tempfile.TemporaryDirectory(prefix="mc-rt-") as tmp:
        bundle, incremental = make_bundle(remote.runner, repo, sha, base, Path(tmp))
        size = bundle.stat().st_size if bundle.exists() else 0
        remote.upload(bundle, remote.state + "\\rt.bundle")
    answer = remote.call("sync", {"commit": sha, "autocrlf": autocrlf})
    how = f"incremental from {base[:10]}" if incremental else "full history"
    say(f"synced {answer.get('commit', sha)[:10]} to {remote.host} ({how}, bundle {size / 1e6:.1f} MB)")
    return 0


def print_result(result: dict, tail: int) -> int:
    """One summary line, the failing ids, the log tail when asked; the exit code to return."""
    kind, outcome = result.get("kind", "?"), result.get("outcome", "?")
    counts = result.get("counts") or {}
    numbers = ", ".join(f"{v} {k}" for k, v in counts.items()) or ("" if kind == "setup" else "no counts in the log")
    commit = (result.get("commit") or "?")[:10]
    exit_code = result.get("exit")
    seconds = result.get("seconds")
    took = f" in {seconds:.0f} s" if isinstance(seconds, (int, float)) else ""
    if outcome == "skipped":
        say(f"remote setup at {commit}: unchanged (requirements and lockfile hashes match), skipped")
        return 0
    say(f"remote {kind} at {commit}: {outcome.upper()}: " + (f"{numbers} " if numbers else "") + f"(exit {exit_code}){took}")
    for label in result.get("failed", []):
        say(f"  {label}")
    hidden = int(result.get("failed_total", 0)) - len(result.get("failed", []))
    if hidden > 0:
        say(f"  ... and {hidden} more")
    for line in result.get("problems", []):
        say(f"  PROBLEM: {line}")
    if result.get("note"):
        say(f"  {result['note']}")
    if tail:
        for line in result.get("tail", []):
            say(f"  | {line}")
    return result_code(result)


def result_code(result: dict) -> int:
    """A finished run's exit code here: 0 only for a run that ended well (the self-check and the mirror use it too)."""
    kind, outcome, exit_code = result.get("kind", "?"), result.get("outcome", "?"), result.get("exit")
    if outcome == "skipped":
        return 0
    if outcome == "timeout":
        return EXIT_TIMEOUT
    if outcome == "stopped":  # 5.3 E4
        return EXIT_STOPPED
    if outcome == "crashed" or not isinstance(exit_code, int):
        return EXIT_REMOTE_ERROR
    if kind == "setup" and exit_code != 0:
        return EXIT_REMOTE_ERROR
    return exit_code


def wait_for(remote: Remote, tail: int, sleep=time.sleep) -> dict:
    misses = 0
    while True:
        try:
            answer = remote.call("fetch", {"tail": tail}, timeout=60)
            misses = 0
        except ToolError as exc:
            if exc.code not in (EXIT_UNREACHABLE,):
                raise
            misses += 1
            if misses >= POLL_RETRIES:
                raise ToolError(EXIT_UNREACHABLE, "host unreachable while waiting; the run goes on there: "
                                                  "`remote_tests.py fetch --wait` later") from None
            answer = {"state": "running"}
        if answer.get("state") != "running":
            return answer
        sleep(POLL_S)


def finish(remote: Remote, answer: dict, tail: int, save: str | None) -> int:
    if answer.get("state") == "running":
        say(f"still running on {remote.host}: {answer.get('kind')} since {answer.get('started')} "
            f"(fetch --wait brings the result)")
        return EXIT_RUNNING
    if answer.get("state") == "none":
        say("no run on the spare PC yet")
        return EXIT_REMOTE_ERROR
    result = answer.get("result") or {}
    if save and result.get("kind") == "mutants" and result.get("saved"):
        remote.download(result["saved"], Path(save).resolve())
        result["note"] = f"results saved to {save}"
    return print_result(result, tail)


def cmd_run(remote: Remote, kind: str, args: list[str], *, timeout_min: float | None, detach: bool, tail: int,
            save: str | None = None, shard: str | None = None, jobs: int | None = None, sleep=time.sleep) -> int:
    request = {"kind": kind, "args": list(args), "timeout_s": 60 * (timeout_min or DEFAULT_TIMEOUT_MIN[kind]),
               "shard": shard, "jobs": jobs}
    answer = remote.call("start", request)
    if answer.get("skipped"):
        return print_result({"kind": kind, "outcome": "skipped", "commit": answer.get("commit")}, 0)
    if answer.get("cleared_stale"):
        say("note: a stale lock from a run that died was cleared")
    if answer.get("note"):
        say(f"note: {answer['note']}")
    say(f"started {kind} on {remote.host} at {str(answer.get('commit'))[:10]}"
        + (" (detached: fetch brings the result)" if detach else "; waiting for it to end"))
    if detach:
        if save:
            say(f"note: the JSON is copied back by `fetch --save {save}` once the run ends")
        return self_check(remote, tail, save, sleep)
    return finish(remote, wait_for(remote, tail, sleep), tail, save)


def self_check(remote: Remote, tail: int, save: str | None = None, sleep=time.sleep, clock=time.monotonic) -> int:
    """5.2 RW: a detached start checks itself. For up to SELF_CHECK_S (in SELF_CHECK_POLL_S steps, counted, so a fake
    sleep needs no clock) it asks the spare PC about the run: one that already ended in an error prints its result
    with the log's last SELF_CHECK_TAIL lines and returns that nonzero code; one that ended well returns its result's
    code (0); one still going returns 0. A moment without an answer is not an error (the run goes on there); no
    answer at all says so instead of calling the start healthy (still 0)."""
    answers = 0
    ends = clock() + SELF_CHECK_MAX_S  # (fix round) an unanswering host cannot stretch the check to minutes
    for _ in range(max(1, -(-SELF_CHECK_S // SELF_CHECK_POLL_S))):
        sleep(SELF_CHECK_POLL_S)
        left = ends - clock()
        if left <= 0:
            break
        try:
            answer = remote.call("fetch", {"tail": max(tail, SELF_CHECK_TAIL)}, timeout=min(SELF_CHECK_CALL_S, left))
        except ToolError as exc:
            if exc.code != EXIT_UNREACHABLE:
                raise
            continue
        answers += 1
        if answer.get("state") == "running":
            continue
        result = answer.get("result") or {}
        if answer.get("state") == "done" and result_code(result) == 0:
            return finish(remote, answer, tail, save)  # ended well within the check: its line, no log
        say(f"the run on {remote.host} already stopped within {SELF_CHECK_S} s of its start:")
        return finish(remote, answer, max(tail, SELF_CHECK_TAIL), save) or EXIT_REMOTE_ERROR
    if not answers:
        say(f"could not ask {remote.host} in {SELF_CHECK_S} s; the run may be going (fetch brings the result)")
        return 0
    say(f"still running on {remote.host} after {SELF_CHECK_S} s: the start looks healthy "
        "(`remote_tests.py watch` mirrors it for run_watch; fetch brings the result)")
    return 0


def _run_progress():
    """tools/run_progress.py, imported here only: the spare PC's copy of this file (agent.py) runs alone, stdlib only,
    so the local side's progress code is imported when it is used, never at the top."""
    try:
        from tools import run_progress
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import run_progress
    return run_progress


def clear_remote_files(root: Path, keep: str | None = None) -> int:
    """Remove this checkout's mirrored spare-PC progress files (suite "remote") except run `keep`: a fetched result, or
    a new run, makes an earlier run's kept error file old news. Returns how many went."""
    rp = _run_progress()
    gone = 0
    for path, _mtime, body in rp.list_files(Path(root) / rp.RECORD_DIR):
        if body["suite"] == rp.SUITE_REMOTE and body["run"] != keep and rp.remove(path) is None:
            gone += 1
    return gone


class Mirror:
    """5.2 RW: a detached run's state, mirrored into a local progress file of the one contract (tools/run_progress.py:
    suite "remote", host "spare", state running / error / ended) in `root`'s .mc, so tools/run_watch.py sees it like
    any other run. `step()` asks the spare PC once: it returns None while the run goes (the file's `updated` is the
    last answer, so a spare PC silent for long reads as a stall), else the run's exit code here once it ended (the
    file is removed after a good end and kept, state "error", after a bad one until `fetch` brings the result). A run
    already over at the first look is reported, never mirrored."""

    def __init__(self, remote: Remote, root: Path = REPO, pid: int | None = None, quiet: bool = False):
        self.remote, self.root, self.pid, self.quiet = remote, Path(root), pid, quiet
        self.file = None
        self.code: int | None = None
        self.signal = None  # (fix round) the last movement signal seen: the log's size and the counts there

    def run_id(self, answer: dict) -> str:
        """One file per spare-PC run, whatever mirror looks at it: a name from the host, the kind and the start."""
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"mc-remote:{self.remote.host}:{answer.get('kind')}:"
                                                  f"{answer.get('started')}"))

    def movement(self, answer: dict, rp) -> dict:
        """(Fix round) the fields that say whether the run there moves: `moved` changes only when the log grew or the
        counts changed (so a hung run stalls, though every poll refreshes `updated`); the counts, and the time still to
        go (the run's own estimate, else the pace rule, core/agents/eta.pace_left_s, on the spare PC's own run time)."""
        counts = answer.get("progress") or {}
        signal = (answer.get("log_bytes"), counts.get("done"), counts.get("total"))
        fields = {}
        if signal != self.signal or "moved" not in self.file.fields:
            self.signal = signal
            fields["moved"] = rp.utc_iso_ms(self.file.now())
        if type(counts.get("done")) is int:
            fields.update(done=counts["done"], total=counts.get("total"), failed=counts.get("failed") or 0)
            left = counts.get("minutes_left")
            if left is None and isinstance(counts.get("run_s"), (int, float)):
                if str(REPO) not in sys.path:  # run as a script: the repo root is not on the path yet
                    sys.path.insert(0, str(REPO))
                from core.agents import eta
                seconds = eta.pace_left_s(counts["done"], counts.get("total"), counts["run_s"])
                left = None if seconds is None else round(seconds / 60, 1)
            fields["minutes_left"] = left
        return fields

    def step(self) -> int | None:
        if self.code is not None:
            return self.code
        answer = self.remote.call("fetch", {"tail": 0}, timeout=60)
        rp = _run_progress()
        if answer.get("state") == "running":
            if self.file is None:
                run = self.run_id(answer)
                clear_remote_files(self.root, keep=run)
                self.file = rp.RunFile(self.root, rp.SUITE_REMOTE, run=run, pid=self.pid, beat_s=None,
                                       label="remote progress")
                self.file.start(host=rp.HOST_SPARE, state=rp.STATE_RUNNING, **self.movement(answer, rp))
            else:
                self.file.update(state=rp.STATE_RUNNING, **self.movement(answer, rp))
            return None
        if self.file is None:  # over before the first look: its result (unless quiet: run_watch), nothing mirrored
            if self.quiet:
                self.code = result_code(answer.get("result") or {}) if answer.get("state") == "done" else EXIT_REMOTE_ERROR
                return self.code
            say("no run going on the spare PC to mirror")
            self.code = finish(self.remote, answer, 0, None)
            return self.code
        self.code = result_code(answer.get("result") or {}) if answer.get("state") == "done" else EXIT_REMOTE_ERROR
        if self.code == 0:
            self.file.update(state=rp.STATE_ENDED)
            self.file.close()
        else:
            self.file.update(state=rp.STATE_ERROR)
            self.file.close(keep=True)  # until `fetch` brings the result, so a watcher sees it
        return self.code


def cmd_watch(remote: Remote, sleep=time.sleep, root: Path = REPO) -> int:
    """Mirror the spare PC's run until it ends (see Mirror); the exit code is the run's. A moment without an answer
    is skipped: the file then stops being refreshed, which the watcher reads as a stall after its limit. When this
    process stops (it gave up, or was stopped) the file names a dead pid: the watcher says the mirroring stopped."""
    mirror = Mirror(remote, root)
    misses = 0
    while True:
        try:
            code = mirror.step()
            misses = 0
        except ToolError as exc:
            if exc.code != EXIT_UNREACHABLE:
                raise
            misses += 1
            if misses >= MIRROR_GIVE_UP_MISSES:  # the file stays with this dead pid: "no longer mirrored"
                raise ToolError(EXIT_UNREACHABLE, "host unreachable for about 30 min: stopped mirroring; the run "
                                                  "may go on there (`remote_tests.py fetch --wait` later)") from None
            code = None
        if code is not None:
            if mirror.file is not None:
                say(f"the spare PC's run ended: " + ("fine" if code == 0 else f"in an error (exit {code}); fetch brings it"))
            return code
        sleep(POLL_S)


def cmd_stop(remote: Remote, run: str) -> int:
    """5.3 E4: end the named run going on the spare PC (its worker terminates the run's job there)."""
    answer = remote.call("stop", {"run": run}, timeout=STOP_WAIT_S + 30)
    if answer.get("stopped"):
        say(f"stopped on {remote.host}: {answer.get('run')} (fetch shows what it had done)")
        return EXIT_STOPPED
    if answer.get("stopping"):
        say(f"stop asked on {remote.host}: {answer.get('run')} is ending (status shows when it is gone)")
        return EXIT_RUNNING
    return EXIT_REMOTE_ERROR  # Remote.call raises ToolError on an agent error; anything else is unexpected


def cmd_status(remote: Remote) -> int:
    answer = remote.call("status")
    run = answer.get("run", {})
    setup = answer.get("setup") or {}
    say(f"spare PC {remote.host}: commit {str(answer.get('commit') or 'none')[:10]}, {answer.get('cpus')} CPUs")
    say(f"  setup: requirements {str(setup.get('requirements') or 'none')[:12]}, "
        f"lockfile {str(setup.get('lockfile') or 'none')[:12]}"
        + ("" if answer.get("setup_current") else " (out of date for this commit: run setup)"))
    state = run.get("state", "idle")
    if state == "running":
        say(f"  run: {run.get('kind')} going since {run.get('started')} (pid {run.get('pid')})")
    elif state == "stale":
        say("  run: a lock from a run that died (the next run clears it)")
    else:
        last = answer.get("last") or {}
        say("  run: none going" + (f"; last {last.get('kind')} {last.get('outcome')} at {last.get('ended')}"
                                   if last else ""))
    logs = [str(name) for name in answer.get("logs") or []]
    say(f"  run logs there, newest first ({len(logs)}; `fetch --run NAME` reads one)" + (":" if logs else ""))
    for name in logs:
        say(f"    {name}")
    return 0


def cmd_fetch(remote: Remote, wait: bool, tail: int, save: str | None, sleep=time.sleep, root: Path = REPO,
              run: str | None = None) -> int:
    if run:  # 5.2 FF: an older run's own log, read back
        answer = remote.call("fetch", {"tail": tail, "run": run})
        if answer.get("state") != "log":  # review 10: the spare PC's copy predates per-run logs
            say("the spare PC's copy of this tool keeps no per-run logs yet: sync a newer commit there first")
            return EXIT_REMOTE_ERROR
        counts = answer.get("counts") or {}
        numbers = ", ".join(f"{v} {k}" for k, v in counts.items()) or "no counts in the log"
        say(f"remote {answer.get('kind')} run {answer.get('name')}: {numbers} (from its log; its exit code is not kept)")
        for label in answer.get("failed", []):
            say(f"  {label}")
        hidden = int(answer.get("failed_total", 0)) - len(answer.get("failed", []))
        if hidden > 0:
            say(f"  ... and {hidden} more")
        for line in answer.get("problems", []):
            say(f"  PROBLEM: {line}")
        for line in answer.get("tail", []):
            say(f"  | {line}")
        return 0
    answer = wait_for(remote, tail, sleep) if wait else remote.call("fetch", {"tail": tail})
    if answer.get("state") == "done":
        clear_remote_files(root)  # 5.2 RW: the result is here, so a mirrored run's kept error file has done its job
    return finish(remote, answer, tail, save)


# ----------------------------------------------------------------------------------------------- the agent (remote)


def parse_pytest(text: str) -> dict:
    """Counts from pytest's last summary line and the ids from its short summary (FAILED / ERROR lines)."""
    counts: dict[str, int] = {}
    for line in reversed(text.splitlines()):
        stripped = line.strip().strip("=").strip()
        if re.search(r"\bin [\d.]+s\b", stripped) and re.search(r"\d+ (passed|failed|error|skipped|deselected|"
                                                                r"xfailed|xpassed|no tests ran)", stripped + " "):
            for number, word in re.findall(r"(\d+) (passed|failed|errors?|skipped|deselected|xfailed|xpassed|"
                                           r"warnings?|rerun)", stripped):
                key = {"error": "errors", "warning": "warnings"}.get(word, word)
                counts[key] = counts.get(key, 0) + int(number)
            break
    failed = []
    for line in text.splitlines():
        match = re.match(r"^(FAILED|ERROR) (.+?)(?: - .*)?$", line.rstrip())  # an id may hold spaces ([x y])
        if match and match.group(2) not in failed:
            failed.append(match.group(2))
    return {"counts": counts, "failed": failed}


def parse_mutants(text: str) -> dict:
    """The mutation tool's summary line ("N mutants in Xs: a caught, ...") and its PROBLEM lines."""
    counts: dict[str, int] = {}
    for line in reversed(text.splitlines()):
        match = re.match(r"^(\d+) mutants (?:in [\d.]+s|merged)[^:]*: (.*)$", line.strip())
        if match:
            counts["mutants"] = int(match.group(1))
            for number, word in re.findall(r"(\d+) ([a-z-]+)", match.group(2)):
                counts[word] = int(number)
            break
    problems = [line.strip()[len("PROBLEM: "):] for line in text.splitlines()
                if line.strip().startswith("PROBLEM: ")]
    regressions = [line.strip() for line in text.splitlines() if line.strip().startswith("REGRESSION")]
    return {"counts": counts, "failed": [], "problems": problems + regressions}


PYTEST_OUTCOME = {0: "passed", 1: "failed", 2: "error (interrupted or a collection error)",
                  3: "error (pytest internal error)", 4: "error (usage)", 5: "no tests ran"}


def outcome_of(kind: str, exit_code: int | None, timed_out: bool) -> str:
    if timed_out:
        return "timeout"
    if exit_code is None:
        return "crashed"
    if kind == "pytest":
        return PYTEST_OUTCOME.get(exit_code, f"error (exit {exit_code})")
    if kind == "mutants":
        return {0: "clean", 1: "problems", 2: "error (the unmutated copy fails, or usage)"}.get(
            exit_code, f"error (exit {exit_code})")
    return "done" if exit_code == 0 else "failed"


def tail_lines(path: Path, n: int) -> list[str]:
    if n <= 0 or not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return lines[-min(n, MAX_TAIL):]


def sha_of(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def setup_hashes(repo: Path) -> dict:
    return {"requirements": sha_of(repo / "requirements.txt"),
            "lockfile": sha_of(repo / "frontend" / "pnpm-lock.yaml")}


def read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_json(path: Path, value: dict) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temp, path)


def setup_plan(repo: Path, marker: dict | None) -> dict:
    """What setup has to do: the venv when requirements.txt changed (or the venv is missing), pnpm when the lockfile
    changed (or node_modules is missing). Nothing: skipped."""
    now = setup_hashes(repo)
    marker = marker or {}
    venv_ok = (repo / ".venv" / "Scripts" / "python.exe").exists() or (repo / ".venv" / "bin" / "python").exists()
    node_ok = (repo / "frontend" / "node_modules").exists() or now["lockfile"] is None
    return {"venv": not venv_ok or marker.get("requirements") != now["requirements"],
            "pnpm": not node_ok or marker.get("lockfile") != now["lockfile"], "hashes": now}


def pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def process_started(pid) -> float | None:
    """When the process began (epoch seconds), or None when that cannot be told (not Windows, no access)."""
    if os.name != "nt" or not isinstance(pid, int) or pid <= 0:
        return None
    import ctypes
    kernel = ctypes.windll.kernel32
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return None
        return times[0].value / 1e7 - 11644473600  # FILETIME (100 ns since 1601) to epoch seconds
    finally:
        kernel.CloseHandle(handle)


STALE_SPAWN_S = 120  # a lock with no pid this old: the start died before the worker began


class Lock:
    """One run at a time: `<state>\\run.lock`, made with O_EXCL. A lock whose worker is not alive is stale and is
    cleared by the next start."""

    def __init__(self, state: Path, alive=None, clock=time.time, started=None):
        self.path = state / "run.lock"
        self.alive = alive or (lambda pid: pid_alive(pid))  # looked up per call (tests replace pid_alive)
        self.started = started or (lambda pid: process_started(pid))
        self.clock = clock

    def read(self) -> dict | None:
        return read_json(self.path) if self.path.exists() else None

    def state(self) -> tuple[str, dict | None]:
        held = self.read()
        if not self.path.exists():
            return "idle", None
        if held is None:
            return ("stale", None) if self.clock() - self.path.stat().st_mtime > STALE_SPAWN_S else ("running", None)
        if held.get("pid") is None:
            return ("running", held) if self.clock() - float(held.get("created", 0)) < STALE_SPAWN_S else ("stale", held)
        if not self.alive(held["pid"]):
            return "stale", held
        began = self.started(held["pid"])
        if began is not None and began > float(held.get("created", 0)) + STALE_SPAWN_S:
            return "stale", held  # that pid is a newer process: the run's own process is gone (pid reused)
        return "running", held

    def acquire(self, info: dict) -> bool:
        """True and the lock is ours, or False (a live run holds it). A stale lock is cleared first: renamed away and
        checked to be the stale one, so two starts that both saw it stale cannot both clear and take it."""
        state, seen = self.state()
        cleared = False
        if state == "running":
            return False
        if state == "stale":
            aside = self.path.with_name(f"run.lock.stale-{uuid.uuid4().hex}")
            try:
                os.replace(self.path, aside)
            except OSError:
                return False  # another start moved it first
            moved = read_json(aside)
            if (moved or {}).get("token") != (seen or {}).get("token"):  # we moved a lock just taken by another start
                try:
                    os.replace(aside, self.path)
                except OSError:
                    pass
                return False
            aside.unlink(missing_ok=True)
            cleared = True
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({**info, "created": self.clock()}, handle)
        self.cleared_stale = cleared
        return True

    def set_pid(self, token: str, pid: int) -> None:
        """Best effort (the worker also writes its own pid first thing): a failed write leaves pid None, which only
        turns stale after STALE_SPAWN_S."""
        held = self.read() or {}
        if held.get("token") == token:
            try:
                write_json(self.path, {**held, "pid": pid})
            except OSError:
                pass

    def release(self, token: str) -> None:
        held = self.read()
        if held is not None and held.get("token") == token:
            self.path.unlink(missing_ok=True)


def agent_git(repo: Path, args: list[str], timeout: float = 600) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=NUL", *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env,
                          stdin=subprocess.DEVNULL)


def remote_commit(repo: Path) -> str | None:
    if not (repo / ".git").exists():
        return None
    done = agent_git(repo, ["rev-parse", "--verify", "--quiet", "HEAD"], timeout=30)
    return done.stdout.strip() or None if done.returncode == 0 else None


def agent_sync(repo: Path, state: Path, request: dict) -> dict:
    sha = str(request.get("commit", ""))
    if not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", sha):
        return {"error": "sync: not a full commit id", "code": EXIT_COMMIT_REFUSED}
    if Lock(state).state()[0] == "running":
        return {"error": "busy: a run is going on the spare PC", "code": EXIT_BUSY}
    bundle = state / "rt.bundle"
    if not bundle.exists():
        return {"error": "sync: the bundle did not arrive", "code": EXIT_REMOTE_ERROR}
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        if agent_git(repo, ["init", "--quiet"]).returncode != 0:
            return {"error": "sync: git init failed", "code": EXIT_REMOTE_ERROR}
    autocrlf = request.get("autocrlf")
    if autocrlf in ("true", "false", "input"):
        agent_git(repo, ["config", "core.autocrlf", autocrlf])
    steps = [["fetch", "--quiet", "--no-tags", str(bundle), "+refs/heads/rt:refs/heads/rt"],
             ["checkout", "--quiet", "--force", "--detach", sha],
             ["clean", "-fdxq", "-e", "/.venv/", "-e", "/frontend/node_modules/"]]
    for step in steps:
        done = agent_git(repo, step)
        if done.returncode != 0:
            return {"error": f"sync: git {step[0]} failed there", "code": EXIT_REMOTE_ERROR}
    bundle.unlink(missing_ok=True)
    now = remote_commit(repo)
    if now != sha:
        return {"error": "sync: the spare PC is not at the commit after the checkout", "code": EXIT_REMOTE_ERROR}
    return {"commit": now}


def has_option(args: list[str], *names: str) -> bool:
    return any(a == n or a.startswith(n + "=") or (n == "-n" and a.startswith("-n") and a[2:].isdigit())
               for a in args for n in names)


def run_command(kind: str, repo: Path, state: Path, spec: dict) -> list[str] | None:
    """The command a run starts there (setup runs its steps itself)."""
    venv_python = str(repo / ".venv" / "Scripts" / "python.exe") if os.name == "nt" else str(repo / ".venv" / "bin" / "python")
    args = list(spec.get("args") or [])
    if kind == "pytest":
        extra = [] if has_option(args, "-n", "--numprocesses") or "no:xdist" in args else ["-n", str(spec["cpus"])]
        # RTx: the tests marked machine_dependent (pytest.ini) are left out here unless the caller gives its own -m
        own_marker = any(a == "-m" or (a.startswith("-m") and not a.startswith("--")) for a in args)
        extra += [] if own_marker else ["-m", f"not {MACHINE_MARK}"]
        return [venv_python, "-m", "pytest", *extra, *args]
    if kind == "mutants":
        command = [venv_python, str(repo / "tools" / "mutation_check.py"), str(state / "scratch"),
                   "--save", str(state / "mutants.json")]
        if spec.get("shard"):
            command += ["--shard", str(spec["shard"])]
        if spec.get("jobs"):
            command += ["--jobs", str(spec["jobs"])]
        command += [f"--deselect={test}" for test in spec.get("machine_dependent") or []]  # RTx: targeting stays on
        # RTx, measured on the spare PC (2026-12-02): its first pass takes 6553 s (the tool's default limit is 7200 s) and
        # 24 of 127 mutants ran past the 300 s per-run limit that one PC here keeps; the caller's own values win
        if not has_option(args, "--baseline-timeout"):
            command += ["--baseline-timeout", str(MUTANTS_BASELINE_TIMEOUT_S)]
        if not has_option(args, "--timeout"):
            command += ["--timeout", str(MUTANTS_RUN_TIMEOUT_S)]
        return command + args
    return None


def agent_start(repo: Path, state: Path, request: dict, spawn=None, alive=None) -> dict:
    kind = request.get("kind")
    if kind not in ("setup", "pytest", "mutants"):
        return {"error": f"unknown run kind {kind!r}", "code": EXIT_REMOTE_ERROR}
    commit = remote_commit(repo)
    if commit is None:
        return {"error": "nothing synced on the spare PC yet: run sync first", "code": EXIT_REMOTE_ERROR}
    plan = setup_plan(repo, read_json(state / "setup.json"))
    if kind == "setup" and not plan["venv"] and not plan["pnpm"]:
        return {"skipped": True, "commit": commit}
    if kind != "setup" and plan["venv"]:
        return {"error": "setup needed: requirements.txt changed or there is no venv there (run setup)",
                "code": EXIT_REMOTE_ERROR}
    if kind == "mutants" and request.get("shard") and not valid_shard(request["shard"]):
        return {"error": "--shard takes i/n with 1 <= i <= n", "code": EXIT_REMOTE_ERROR}
    lock = Lock(state, alive=alive)
    token = uuid.uuid4().hex
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    if not lock.acquire({"token": token, "kind": kind, "commit": commit, "started": started, "pid": None}):
        held = lock.read() or {}
        return {"error": f"busy: a {held.get('kind', 'run')} is going on the spare PC (since {held.get('started')})",
                "code": EXIT_BUSY}
    spec = {"token": token, "kind": kind, "commit": commit, "started": started, "args": request.get("args") or [],
            "timeout_s": float(request.get("timeout_s") or 3600), "shard": request.get("shard"),
            "jobs": request.get("jobs"), "cpus": os.cpu_count() or 2, "plan": plan, "repo": str(repo),
            "state": str(state)}
    (state / "result.json").unlink(missing_ok=True)
    write_json(state / "run.json", spec)
    try:
        pid = (spawn or spawn_worker)(state)
    except OSError as exc:
        lock.release(token)
        return {"error": f"could not start the run there ({exc.__class__.__name__})", "code": EXIT_REMOTE_ERROR}
    lock.set_pid(token, pid)
    answer = {"started": True, "commit": commit, "pid": pid, "cleared_stale": getattr(lock, "cleared_stale", False)}
    if kind != "setup" and plan["pnpm"]:
        answer["note"] = "frontend/node_modules is out of date for this commit (run setup); Python tests do not use it"
    return answer


def spawn_worker(state: Path) -> int:
    """The run as a process of its own that outlives the ssh session: detached, its own process group, and out of
    the session's job object (Windows OpenSSH kills the job when the session ends)."""
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200 | 0x01000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | BREAKAWAY_FROM_JOB
    process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "agent", "worker", str(state)],
                               creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, close_fds=True, cwd=str(state))
    return process.pid


class RunJob:
    """5.3 E4: a Windows job object for one run (stdlib ctypes only: this file runs alone on the spare PC). The command
    starts suspended, joins the job and only then runs, so all it starts is in the job; terminate() ends them all
    (TerminateJobObject), and the job's kill-on-close ends them too if the worker itself dies. None of it elsewhere."""

    CREATE_SUSPENDED = 0x00000004
    KILL_ON_JOB_CLOSE = 0x00002000

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w

        class Basic(ctypes.Structure):
            _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", w.DWORD), ("c", ctypes.c_size_t),
                        ("d", ctypes.c_size_t), ("e", w.DWORD), ("f", ctypes.c_size_t), ("g", w.DWORD), ("h", w.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("Basic", Basic), ("Io", ctypes.c_uint64 * 6), ("i", ctypes.c_size_t), ("j", ctypes.c_size_t),
                        ("k", ctypes.c_size_t), ("m", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = w.HANDLE
        k32.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
        k32.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        k32.TerminateJobObject.argtypes = [w.HANDLE, ctypes.c_uint]
        k32.CloseHandle.argtypes = [w.HANDLE]
        self.ctypes, self.k32 = ctypes, k32
        self.ntdll = ctypes.WinDLL("ntdll")
        self.ntdll.NtResumeProcess.argtypes = [w.HANDLE]
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended()
        limits.Basic.LimitFlags = self.KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            k32.CloseHandle(handle)
            raise error
        self.handle = handle

    def start(self, command: list[str], **kwargs) -> subprocess.Popen:
        flags = kwargs.pop("creationflags", 0) | self.CREATE_SUSPENDED
        process = subprocess.Popen(command, creationflags=flags, **kwargs)
        try:
            if not self.k32.AssignProcessToJobObject(self.handle, int(process._handle)):
                raise self.ctypes.WinError(self.ctypes.get_last_error())
            if self.ntdll.NtResumeProcess(int(process._handle)) != 0:
                raise OSError("could not resume the run's process")
        except BaseException:
            process.kill()  # still suspended: it started nothing
            raise
        return process

    def terminate(self) -> bool:
        return bool(self.k32.TerminateJobObject(self.handle, 1))

    def close(self) -> None:
        if self.handle:
            self.k32.CloseHandle(self.handle)  # kill-on-close: anything left in the job ends here
            self.handle = None


def stop_requested(state: Path, token: str) -> bool:
    """5.3 E4: whether a stop request for the run with this token is waiting."""
    asked = read_json(state / STOP_FILE)
    return bool(asked) and asked.get("token") == token


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=60)
        except (subprocess.TimeoutExpired, OSError):
            pass  # the run still counts as timed out
    else:
        try:
            os.killpg(pid, 9)
        except OSError:
            pass


def run_logged(command: list[str], cwd: Path, log, env: dict, deadline: float, stop=None) -> tuple[int | None, bool]:
    """(exit code, timed out). The output goes to the open log. 5.3 E4: on Windows the command runs in its own job
    (RunJob), so a timeout or a stop request (`stop()` true, asked every STOP_POLL_S) ends its whole tree; a stopped run
    returns (None, False) and the caller tells it from a crash by the request."""
    log.write(f"$ {' '.join(command)}\n")
    log.flush()
    kwargs = {"creationflags": 0x00000200} if os.name == "nt" else {"start_new_session": True}
    job = None
    if os.name == "nt":
        try:
            job = RunJob()
        except OSError:
            job = None  # no job: the old taskkill path
    opts = dict(cwd=str(cwd), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, **kwargs)
    process = job.start(command, **opts) if job else subprocess.Popen(command, **opts)

    def end_tree() -> None:
        if not (job and job.terminate()):
            kill_tree(process.pid)
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            pass

    try:
        while True:
            left = deadline - time.monotonic()
            try:
                return process.wait(timeout=max(0.05, min(STOP_POLL_S, left))), False
            except subprocess.TimeoutExpired:
                pass
            if stop is not None and stop():
                end_tree()
                return None, False
            if time.monotonic() >= deadline:
                end_tree()
                return None, True
    finally:
        if job:
            job.close()


def setup_steps(repo: Path, spec: dict) -> list[tuple[str, list[tuple[list[str], Path]]]]:
    """The parts setup has to run, each with its commands: ("requirements", venv + pip), ("lockfile", pnpm).

    pnpm uses its hoisted layout there (real folders, no junctions): the runner account's ssh sessions refuse to
    follow junctions a non-admin user made ("untrusted mount point", Windows error 448), which pnpm's default
    layout is built from. The versions are the lockfile's either way."""
    plan = spec["plan"]
    parts: list[tuple[str, list[tuple[list[str], Path]]]] = []
    venv_python = str(repo / ".venv" / "Scripts" / "python.exe") if os.name == "nt" else str(repo / ".venv" / "bin" / "python")
    if plan["venv"]:
        parts.append(("requirements", [
            ([sys.executable, "-m", "venv", "--clear", str(repo / ".venv")], repo),
            ([venv_python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "-q",
              "-r", str(repo / "requirements.txt")], repo)]))
    if plan["pnpm"] and plan["hashes"]["lockfile"]:
        pnpm = shutil.which("pnpm") or "pnpm"
        parts.append(("lockfile", [([pnpm, "install", "--frozen-lockfile", "--config.node-linker=hoisted",
                                     "--config.confirm-modules-purge=false"],
                                    repo / "frontend")]))
    return parts


def collect_machine_dependent(repo: Path, env: dict) -> list[str]:
    """RTx: the ids of the tests marked machine_dependent, for the mutation tool's --deselect (it has no -m). Empty
    when the collection fails: the run then goes on and its own first pass says what failed."""
    venv_python = str(repo / ".venv" / "Scripts" / "python.exe") if os.name == "nt" else str(repo / ".venv" / "bin" / "python")
    try:
        done = subprocess.run([venv_python, "-m", "pytest", "--collect-only", "-q", "-m", MACHINE_MARK,
                               "-p", "no:cacheprovider", "-p", "no:xdist"], cwd=str(repo), env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in done.stdout.splitlines() if "::" in line and not line.startswith(" ")]


# 5.2 FF: one log per run there, `<state>\logs\<kind>-<YYYYMMDD-HHMMSS>.log` (the run's start), the newest KEEP_LOGS kept;
# `run.log` stays the current run's log: a hard link to that file (the same bytes under both names), or, where a link
# cannot be made, a copy written when the run ends (readers then use the run's own log, named in run.json, meanwhile).
LOG_DIR = "logs"
KEEP_LOGS = 10
CURRENT_LOG = "run.log"
LOG_NAME = re.compile(r"(?P<kind>setup|pytest|mutants)-(?P<stamp>\d{8}-\d{6})(?:-(?P<n>\d+))?\.log")


def log_order(name: str) -> tuple[str, int]:
    """A run log's place in time, from its name (start stamp, then the -n of a second run in the same second)."""
    match = LOG_NAME.fullmatch(name)
    return (match["stamp"], int(match["n"] or 1)) if match else ("", 0)


def list_logs(state: Path) -> list[str]:
    """The run logs there, newest first (names only)."""
    try:
        names = [p.name for p in (state / LOG_DIR).iterdir() if LOG_NAME.fullmatch(p.name) and p.is_file()]
    except OSError:
        return []
    return sorted(names, key=log_order, reverse=True)


def start_run_log(state: Path, kind: str, started: str) -> Path:
    """Create this run's own log (its name from the kind and the start, "2026-12-04 10:15:00" -> 20261204-101500),
    keep only the newest KEEP_LOGS, and make run.log the same file. Returns the run's own log."""
    folder = state / LOG_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = re.sub(r"\D", "", started or time.strftime("%Y%m%d%H%M%S"))[:14].ljust(14, "0")
    base = f"{kind}-{stamp[:8]}-{stamp[8:]}"
    path, n = folder / f"{base}.log", 2
    while path.exists():
        path, n = folder / f"{base}-{n}.log", n + 1
    path.touch()
    for old in list_logs(state)[KEEP_LOGS:]:
        if old != path.name:
            try:
                (folder / old).unlink()
            except OSError:
                pass  # held for a moment: the next run removes it
    current = state / CURRENT_LOG
    try:
        current.unlink(missing_ok=True)
    except OSError:
        return path  # held by a reader: run.log is replaced (never written through) when the run ends
    try:
        os.link(path, current)
    except OSError:
        pass  # no link here: run.log is replaced by a copy when the run ends
    return path


def current_log(state: Path) -> Path:
    """The current (or last) run's log: its own file named in run.json when it is there, else run.log."""
    name = (read_json(state / "run.json") or {}).get("log")
    if isinstance(name, str) and LOG_NAME.fullmatch(name) and (state / LOG_DIR / name).is_file():
        return state / LOG_DIR / name
    return state / CURRENT_LOG


def keep_current(state: Path, log_path: Path) -> None:
    """run.log is the run's own log at the end: when it is not the same file (no hard link), a copy put in its place
    with os.replace, never written through (review 9: run.log may still be a link to an earlier run's own log).
    Never raises."""
    current = state / CURRENT_LOG
    temp = state / f"{CURRENT_LOG}.tmp"
    try:
        if log_path != current and not (current.exists() and os.path.samefile(log_path, current)):
            shutil.copyfile(log_path, temp)
            os.replace(temp, current)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def agent_worker(state: Path, runner=run_logged) -> int:
    spec = read_json(state / "run.json") or {}
    token, kind = spec.get("token", ""), spec.get("kind", "")
    repo = Path(spec.get("repo", ""))
    lock = Lock(state)
    lock.set_pid(token, os.getpid())  # first thing: the lock names a live process even if the start's write failed
    stop = lambda: stop_requested(state, token)  # noqa: E731 - 5.3 E4: `stop --run` for this run
    env = {**os.environ, "MC_TEST_RECORD": "0", "PYTHONIOENCODING": "utf-8"}
    deadline = time.monotonic() + float(spec.get("timeout_s", 3600))
    began = time.time()
    exit_code: int | None = None
    timed_out = False
    log_path = state / CURRENT_LOG
    try:
        log_path = start_run_log(state, kind, spec.get("started", ""))  # 5.2 FF: its own log, kept with the last 10
        write_json(state / "run.json", {**spec, "log": log_path.name})
        with open(log_path, "w", encoding="utf-8", errors="replace") as log:
            if kind == "setup":
                exit_code = 0
                for part, commands in setup_steps(repo, spec):
                    for command, cwd in commands:
                        exit_code, timed_out = runner(command, cwd, log, env, deadline, stop=stop)
                        if exit_code != 0:
                            break
                    if exit_code != 0:
                        break
                    # each part is recorded once it is done, so a later failure does not redo it
                    marker = read_json(state / "setup.json") or {}
                    write_json(state / "setup.json", {**marker, part: spec["plan"]["hashes"][part]})
            else:
                if kind == "mutants":
                    shutil.rmtree(state / "scratch", ignore_errors=True)
                    (state / "mutants.json").unlink(missing_ok=True)
                if kind == "mutants":
                    spec["machine_dependent"] = collect_machine_dependent(repo, env)
                command = run_command(kind, repo, state, spec)
                exit_code, timed_out = runner(command, repo, log, env, deadline, stop=stop)
        keep_current(state, log_path)
        text = log_path.read_text(encoding="utf-8", errors="replace")
        parsed = parse_mutants(text) if kind == "mutants" else parse_pytest(text) if kind == "pytest" else \
            {"counts": {}, "failed": []}
        stopped = exit_code is None and not timed_out and stop()  # 5.3 E4
        result = {"kind": kind, "commit": spec.get("commit"), "exit": exit_code,
                  "outcome": "stopped" if stopped else outcome_of(kind, exit_code, timed_out), "counts": parsed["counts"],
                  "failed": parsed["failed"][:MAX_FAILED_IDS], "failed_total": len(parsed["failed"]),
                  "problems": parsed.get("problems", [])[:MAX_FAILED_IDS], "started": spec.get("started"),
                  "ended": time.strftime("%Y-%m-%d %H:%M:%S"), "seconds": round(time.time() - began, 1),
                  "log": log_path.name}
        if kind == "mutants" and (state / "mutants.json").exists():
            result["saved"] = str(state / "mutants.json")
        write_json(state / "result.json", result)
    except Exception as exc:  # the result must say the run died, whatever happened
        write_json(state / "result.json", {"kind": kind, "commit": spec.get("commit"), "exit": None,
                                            "outcome": "crashed", "counts": {}, "failed": [], "failed_total": 0,
                                            "note": f"the run there failed: {exc.__class__.__name__}",
                                            "started": spec.get("started"),
                                            "ended": time.strftime("%Y-%m-%d %H:%M:%S")})
    finally:
        lock.release(token)
        if stop_requested(state, token):
            (state / STOP_FILE).unlink(missing_ok=True)  # 5.3 E4: the request has done its job
    return 0


def agent_stop(state: Path, request: dict, sleep=time.sleep, clock=time.monotonic, wait_s: float = STOP_WAIT_S) -> dict:
    """5.3 E4: `stop --run NAME`: ask the worker of the run going there, if NAME is its log, to end it; wait up to
    `wait_s` for the run to end. Never stops another run than the one named."""
    name = str(request.get("run") or "").strip()
    name = name[:-4] if name.endswith(".log") else name
    lock_state, held = Lock(state).state()
    if lock_state != "running":
        return {"error": "no run is going on the spare PC", "code": EXIT_REMOTE_ERROR}
    spec = read_json(state / "run.json") or {}
    current = str(spec.get("log") or "")
    current = current[:-4] if current.endswith(".log") else current
    if not name or name != current or spec.get("token") != (held or {}).get("token"):
        return {"error": f"the run going there is {current or 'one without a log name'}, not {name or '(none named)'}: "
                         "nothing was stopped", "code": EXIT_REMOTE_ERROR}
    write_json(state / STOP_FILE, {"token": spec["token"], "run": name, "asked": time.strftime("%Y-%m-%d %H:%M:%S")})
    end = clock() + wait_s
    while clock() < end:
        if Lock(state).state()[0] != "running":
            return {"stopped": True, "run": name}
        sleep(1.0)
    return {"stopping": True, "run": name}


def agent_progress(repo: Path) -> dict | None:
    """5.2 RW: the counts of the newest live progress file in the spare PC's repo (tools/run_progress.py's contract,
    read here with the stdlib only): {"done", "total", "failed", "minutes_left", "run_s"}, numbers only, or None.
    run_s is `moved` - `tested` on the spare PC's own clock (a pytest run), for the pace rule on this side."""
    try:
        files = sorted((p for p in (repo / ".mc").glob("test-progress-*.json") if p.stat().st_size <= 2048),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        body = json.loads(files[0].read_text(encoding="ascii")) if files else None
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    out = {k: body.get(k) for k in ("done", "total", "failed")}
    if not all(v is None or type(v) is int for v in out.values()) or type(out["done"]) is not int:
        return None
    left = body.get("minutes_left")
    out["minutes_left"] = left if type(left) in (int, float) and left >= 0 else None
    out["run_s"] = None
    try:
        fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
        out["run_s"] = max(0.0, (datetime.strptime(body["moved"], fmt) - datetime.strptime(body["tested"], fmt))
                           .total_seconds())
    except (KeyError, TypeError, ValueError):
        pass
    return out


def agent_fetch_log(state: Path, request: dict) -> dict:
    """5.2 FF: `fetch --run NAME`: an older run's log there, read back as a result (its counts and failing ids, from
    the log; no exit code: that run's result file is gone)."""
    name = str(request.get("run") or "")
    name = name if name.endswith(".log") else name + ".log"
    match = LOG_NAME.fullmatch(name)
    path = state / LOG_DIR / name
    if not match or not path.is_file():
        return {"error": f"no run log named {request.get('run')!r} there (`status` lists them)", "code": EXIT_REMOTE_ERROR}
    kind = match["kind"]
    text = path.read_text(encoding="utf-8", errors="replace")
    parsed = parse_mutants(text) if kind == "mutants" else parse_pytest(text) if kind == "pytest" else \
        {"counts": {}, "failed": []}
    return {"state": "log", "name": name, "kind": kind, "counts": parsed["counts"],
            "failed": parsed["failed"][:MAX_FAILED_IDS], "failed_total": len(parsed["failed"]),
            "problems": parsed.get("problems", [])[:MAX_FAILED_IDS], "tail": tail_lines(path, int(request.get("tail") or 0))}


def agent_fetch(state: Path, request: dict) -> dict:
    if request.get("run"):
        return agent_fetch_log(state, request)
    lock_state, held = Lock(state).state()
    if lock_state == "running":
        answer = {"state": "running", "kind": (held or {}).get("kind"), "started": (held or {}).get("started")}
        try:  # 5.2 RW: movement signals for the mirror's stall check (numbers only)
            answer["log_bytes"] = current_log(state).stat().st_size
        except OSError:
            answer["log_bytes"] = None
        repo = request.get("repo")
        answer["progress"] = agent_progress(Path(repo)) if repo else None
        return answer
    result = read_json(state / "result.json")
    if result is None:
        if lock_state == "stale":
            return {"state": "done", "result": {"kind": (held or {}).get("kind"), "commit": (held or {}).get("commit"),
                                                "outcome": "crashed", "exit": None,
                                                "note": "the run died without a result"}}
        return {"state": "none"}
    tail = int(request.get("tail") or 0)
    if tail:
        result["tail"] = tail_lines(current_log(state), tail)
    return {"state": "done", "result": result}


def agent_status(repo: Path, state: Path) -> dict:
    lock_state, held = Lock(state).state()
    last = read_json(state / "result.json")
    marker = read_json(state / "setup.json")
    plan = setup_plan(repo, marker) if (repo / ".git").exists() else {"venv": True, "pnpm": True}
    return {"commit": remote_commit(repo), "cpus": os.cpu_count(), "setup": marker,
            "setup_current": not plan["venv"] and not plan["pnpm"],
            "run": {"state": lock_state, **({k: held.get(k) for k in ("kind", "started", "pid", "commit")}
                                           if held else {})},
            "last": {k: last.get(k) for k in ("kind", "outcome", "ended")} if last else None,
            "logs": list_logs(state)}  # 5.2 FF: newest first


def agent_main(argv: list[str]) -> int:
    """The spare PC's side: `agent.py agent <verb>` with one JSON request on stdin, or `agent.py agent worker
    <state>` (the detached run)."""
    if argv[:1] == ["worker"] and len(argv) == 2:
        return agent_worker(Path(argv[1]))
    try:
        request = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        request = {}
    if request.get("agent_sha") != hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest():
        print("agent out of date", file=sys.stderr)
        return AGENT_STALE
    repo, state = Path(request["repo"]), Path(request["state"])
    state.mkdir(parents=True, exist_ok=True)
    verb = argv[0] if argv else ""
    if verb == "status":
        answer = agent_status(repo, state)
    elif verb == "sync":
        answer = agent_sync(repo, state, request)
    elif verb == "start":
        answer = agent_start(repo, state, request)
    elif verb == "fetch":
        answer = agent_fetch(state, request)
    elif verb == "stop":  # 5.3 E4
        answer = agent_stop(state, request)
    else:
        answer = {"error": f"unknown request {verb!r}", "code": EXIT_REMOTE_ERROR}
    print(JSON_MARK + json.dumps(answer), flush=True)
    return 0


# ----------------------------------------------------------------------------------------------- command line


def valid_shard(text) -> bool:
    match = re.fullmatch(r"(\d+)/(\d+)", str(text))
    return bool(match) and 1 <= int(match.group(1)) <= int(match.group(2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"ssh host alias (default {DEFAULT_HOST})")
    parser.add_argument("--root", default=DEFAULT_ROOT, help=f"the repo on the spare PC (default {DEFAULT_ROOT}); "
                        "its state folder is the same path plus -state")
    parser.add_argument("--remote-python", default=DEFAULT_REMOTE_PYTHON, help="Python on the spare PC (default python)")
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync", help="send exactly this commit's tracked tree")
    sync.add_argument("commit")
    for name, text in (("setup", "create or refresh the venv and node_modules there when their hashes changed"),
                       ("pytest", "the full suite there, or the pytest arguments after --"),
                       ("mutants", "the mutation tool there, with its share (--shard i/n) and its arguments after --")):
        run = sub.add_parser(name, help=text)
        run.add_argument("--detach", action="store_true", help="start it and return; fetch brings the result")
        run.add_argument("--timeout", type=float, help=f"minutes before the run is stopped "
                         f"(default {DEFAULT_TIMEOUT_MIN[name]})")
        run.add_argument("--tail", type=int, default=0, help="show the last N lines of its log")
        if name == "mutants":
            run.add_argument("--shard", help="i/n: this machine's share of the selected mutants")
            run.add_argument("--jobs", type=int, help="mutation_check --jobs there")
            run.add_argument("--save", help="copy the run's --save JSON back to this path here")
        if name != "setup":
            run.add_argument("args", nargs="*", help="arguments after --")
    sub.add_parser("status", help="the spare PC's commit, setup hashes and whether a run is going")
    sub.add_parser("watch", help="5.2 RW: mirror the run going there into a local progress file (suite remote) until "
                   "it ends, for tools/run_watch.py; exits with the run's code")
    fetch = sub.add_parser("fetch", help="the last run's result")
    fetch.add_argument("--wait", action="store_true", help="wait for a run that is going to end")
    fetch.add_argument("--tail", type=int, default=0, help="show the last N lines of its log")
    fetch.add_argument("--save", help="a mutants run: copy its --save JSON back to this path here")
    fetch.add_argument("--run", metavar="NAME", help="5.2 FF: an older run's own log there instead (its counts and "
                       "failing ids; with --tail its last lines); `status` lists the names")
    stop = sub.add_parser("stop", help="5.3 E4: end the run going there (its whole process tree), named by its log")
    stop.add_argument("--run", metavar="NAME", required=True, help="the run's log name as `status` lists it")
    return parser


def main(argv: list[str] | None = None, runner: Runner | None = None, sleep=time.sleep) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["agent"]:  # the spare PC's side (this file there is <state>\agent.py)
        return agent_main(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "mutants" and args.shard and not valid_shard(args.shard):
        parser.error(f"--shard takes i/n with 1 <= i <= n, not {args.shard!r}")
    if args.command == "fetch" and args.run and (args.wait or args.save):
        parser.error("--run reads an older run's log: not with --wait or --save (those are for the last run)")
    try:
        remote = Remote(args.host, args.root, args.remote_python, runner)
        if args.command == "sync":
            return cmd_sync(remote, args.commit)
        if args.command == "status":
            return cmd_status(remote)
        if args.command == "watch":
            return cmd_watch(remote, sleep)
        if args.command == "stop":
            return cmd_stop(remote, args.run)
        if args.command == "fetch":
            return cmd_fetch(remote, args.wait, args.tail, args.save, sleep, run=args.run)
        return cmd_run(remote, args.command, getattr(args, "args", []), timeout_min=args.timeout, detach=args.detach,
                       tail=args.tail, save=getattr(args, "save", None), shard=getattr(args, "shard", None),
                       jobs=getattr(args, "jobs", None), sleep=sleep)
    except ToolError as exc:
        say(exc.line)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
