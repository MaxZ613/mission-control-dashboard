"""Synthetic fixtures for stage 3 A2: registry files, desktop session index files, fake liveness, collector subprocesses.

Written by hand: no record is copied from a real file. The shapes follow the A2 shape probe (key names and value types only):
registry `procStart` is a decimal FILETIME string, the timestamps are epoch-millisecond ints, desktop ids are local_<uuid>.
Every content field holds a canary so the tests can prove it never reaches the store or a log.
"""

import json
import os
import subprocess

import children
import sys
import time
from pathlib import Path

import agents_fixtures as fx

ROOT = Path(__file__).resolve().parent.parent
# the BASE interpreter: the venv's python.exe is a launcher that runs the real one as a child, so its pid would not be the
# collector's own pid. The collector needs only the standard library and the repo (cwd).
PY = getattr(sys, "_base_executable", None) or sys.executable

EPOCH_FILETIME = 116444736000000000
T0_MS = int(fx.BASE.timestamp() * 1000)  # 2026-11-15T12:00:00Z (the agents_fixtures BASE)
FT0 = EPOCH_FILETIME + T0_MS * 10_000  # a process created at T0

# title-like canaries: plain words (nothing a redaction rule flags), plus key shapes, paths and addresses
TITLE = "AcmeMergerSecretTitle"
REG_CANARIES = {
    "name": TITLE, "formerNames": [{"name": "AcmeFormerTitleCanary", "since": T0_MS}],
    "cwd": "C:\\Users\\someone\\canary\\secret-project", "messagingSocketPath": "\\\\.\\pipe\\canary-pipe-secret",
    "hostSessionId": "canary-host-session", "nameSource": "user", "nameSince": T0_MS, "peerProtocol": 1,
    "peerFeatures": ["notify_idle"], "pidDomain": "canary.person@canary.example.org",
}
DESK_CANARIES = {
    "title": TITLE, "previousTitles": ["AcmeOldTitleCanary"], "titleSource": "user",
    "lastTurnReport": "CANARY report " + fx.canary_text(), "turnWrapUp": {"description": "CANARY wrap " + TITLE},
    "postTurnSummary": {"text": "CANARY summary"}, "pendingSystemReminder": "CANARY reminder",
    "promptAppendSnapshot": {"text": fx.canary_text()}, "toolSurfaceSnapshot": {"tools": ["CANARY"]},
    "sideSessionNotes": ["CANARY note"], "remoteMcpServersConfig": [{"url": "https://canary-example.com/mcp",
                                                                      "headers": {"Authorization": "Be" "arer CANARYtoken"}}],
    "cwd": "C:\\Users\\someone\\canary\\secret-project", "originCwd": "C:\\Users\\someone\\canary\\secret-project",
    "worktreePath": "C:\\Users\\someone\\canary\\secret-project\\wt", "branch": "canary/secret-branch",
}
ALL_MARKERS = fx.CANARY_MARKERS + (TITLE, "AcmeFormer", "AcmeOld", "pipe")


def registry_doc(pid_, session, *, status="busy", waiting=None, proc_start=None, started=T0_MS, updated=None,
                 status_at=None, canaries=True, **over) -> dict:
    doc = {"pid": pid_, "sessionId": session, "startedAt": started, "procStart": str(proc_start or FT0 + pid_),
           "version": "2.1.321", "kind": "interactive", "entrypoint": "claude-desktop", "status": status,
           "updatedAt": updated or started + 1000, "statusUpdatedAt": status_at or started + 1000,
           "asksForConvertedSkills": None}
    if waiting is not None:
        doc["waitingFor"] = waiting
    if canaries:
        doc.update(REG_CANARIES)
    doc.update(over)
    return doc


def write_registry(claude_dir: Path, pid, session, **kw) -> Path:
    folder = Path(claude_dir) / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{pid}.json"
    path.write_text(json.dumps(registry_doc(pid, session, **kw)), encoding="utf-8")
    key = folder / f"{pid}.deadbeefcafe.key"  # the peer-messaging secret next to it: must never be opened
    key.write_text("FORBIDDEN-KEY-DO-NOT-READ", encoding="utf-8")
    return path


class FakeLiveness:
    """Stands in for winsec.is_alive: {pid: proc_start digits} are the processes that are running."""

    def __init__(self, alive=None):
        self.alive = dict(alive or {})
        self.calls = []

    def __call__(self, pid, proc_start):
        self.calls.append(pid)
        return self.alive.get(pid) == proc_start


def desktop_id(n: int) -> str:
    return f"local_{n:08x}-0000-4000-8000-{n:012x}"


def desktop_doc(n: int, cli: str, *, spawned_from=None, side=True, wake=None, fork=None, chain=None, depth=None,
                canaries=True, model="claude-opus-5-5", archived=False, last=None, **over) -> dict:
    doc = {"sessionId": desktop_id(n), "cliSessionId": cli, "model": model, "effort": "high",
           "permissionMode": "default", "createdAt": T0_MS, "lastActivityAt": last or T0_MS + n * 1000,
           "completedTurns": 3, "isArchived": archived, "interruptedAwaitingPerson": None, "autoChosenInApp": True}
    if spawned_from is not None:
        doc["spawnedFrom"] = {"sessionId": desktop_id(spawned_from), "sideSession": side, "taskId": "CANARY-task",
                              "name": "CANARY spawn name", "title": TITLE}
        if wake is not None:
            doc["spawnedFrom"]["wakeParent"] = wake
    if fork is not None:
        doc["forkedFromSessionId"] = desktop_id(fork)
    if chain is not None:
        doc["startChain"] = {"depth": depth or 1, "firstSessionId": desktop_id(chain)}
    if canaries:
        doc.update(DESK_CANARIES)
    doc.update(over)
    return doc


def desktop_folder(data_dir: Path, profile="claude_profile1", account="acct-0001", org="org-0001") -> Path:
    folder = Path(data_dir) / profile / "claude-code-sessions" / account / org
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def write_desktop(data_dir: Path, n: int, cli: str, **kw) -> Path:
    folder = desktop_folder(data_dir)
    path = folder / f"{desktop_id(n)}.json"
    path.write_text(json.dumps(desktop_doc(n, cli, **kw)), encoding="utf-8")
    return path


def plant_sign_in_files(data_dir: Path, profile="claude_profile1") -> list[Path]:
    """Sign-in-like neighbours that must never be opened (and the profile folder never listed)."""
    base = Path(data_dir) / profile
    base.mkdir(parents=True, exist_ok=True)
    planted = []
    for rel in ("config.json", "buddy-tokens.json", "Local Storage/leveldb/000003.log", "Cookies",
                "claude-code-sessions/acct-0001/org-0001/scheduled-tasks.json",
                "claude-code-sessions/acct-0001/archived-sessions.idx",
                "claude-code-sessions/acct-0001/org-0001/waiting-input"):
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("FORBIDDEN-SIGN-IN-DO-NOT-READ", encoding="utf-8")
        planted.append(path)
    other = Path(data_dir) / "config.json"
    other.write_text("FORBIDDEN-SIGN-IN-DO-NOT-READ", encoding="utf-8")
    planted.append(other)
    return planted


# --- collector subprocesses: every one is tracked and stopped by its own handle ------------------------------------------------
STARTED: list[subprocess.Popen] = []


def collector_env(tmp: Path) -> dict:
    env = dict(os.environ)
    env["LOCALAPPDATA"] = str(tmp / "localappdata")  # never the real %LOCALAPPDATA%
    env["MC_ANTIGRAVITY_DIR"] = str(tmp / "antigravity")  # never the real ~/.gemini/antigravity (A6)
    env.pop("MC_COLLECTOR_PORT", None)
    env["PYTHONUTF8"] = "1"
    (tmp / "localappdata").mkdir(parents=True, exist_ok=True)
    return env


def collector_args(tmp: Path, *extra, store=None, port=None, channel=True) -> list[str]:
    args = [PY, "-m", "core.agents.collector", "--store", str(store or tmp / "mc" / "agents" / "events.sqlite3"),
            "--secret-dir", str(tmp / "mc"), "--claude-dir", str(tmp / "claude"), "--claude-data-dir", str(tmp / "cdata"),
            # A3d: the enterprise install and the lab index, never the real ones (LOCALAPPDATA is temp; the home is not)
            "--claude-3p-dir", str(tmp / "claude-3p"), "--claude-lab-dir", str(tmp / "lab")]
    if channel:
        args += ["--port", str(port)]
    else:
        args.append("--no-channel")
    return args + list(extra)


def start_collector(tmp: Path, *extra, **kw) -> subprocess.Popen:
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    proc = children.spawn(collector_args(tmp, *extra, **kw), cwd=ROOT, env=collector_env(tmp), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, creationflags=flags)
    STARTED.append(proc)
    return proc


def run_collector(tmp: Path, *extra, timeout=60, **kw) -> subprocess.CompletedProcess:
    proc = start_collector(tmp, *extra, **kw)
    try:
        out, _ = proc.communicate(timeout=timeout)
    finally:
        stop(proc)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, "")


def stop(proc: subprocess.Popen, timeout=10) -> None:
    """Stop a collector we started, by ITS handle (never by image name)."""
    if proc.poll() is None:
        if sys.platform == "win32":  # the pid TREE of the process we started (never by image name)
            children.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
        else:  # pragma: no cover
            proc.kill()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=timeout)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()


def leftovers() -> list[int]:
    return [p.pid for p in STARTED if p.poll() is None]


def wait_for(predicate, timeout=20.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()
