"""Measure the agents collector against the A7 resource budget: CPU < 1 % average, RAM < 80 MB (stage 3 A7).

    python tools/collector_budget.py [--idle-s 300] [--burst 1200] [--burst-rate 35] [--backfill-files 40]
                                     [--backfill-records 1000]
                                     [--agent-mode 50] [--json PATH] [--keep]

Everything is SYNTHETIC and in a fresh temp folder: a .claude tree (live registry sessions held by sleeper child processes,
transcripts), a Claude-Data desktop index, an empty Antigravity folder, LOCALAPPDATA, the store and the secrets. Nothing
real is read. A3d: --agent-mode N adds N synthetic agent-mode sessions of the enterprise install (a Claude-3p folder:
each session its own .claude with a transcript and a registry file, an index entry next to it, a dated usage ledger) and
a .claude-desktop-lab Code-tab index; the collector watches them as extra roots. The collector runs with the logon task's exact program and arguments (the base pythonw.exe,
-E -s -S -m core.agents.collector --background) plus the temp-folder flags, from this checkout.

Phases, each measured by the collector's pid (GetProcessTimes for CPU, K32GetProcessMemoryInfo for RAM; standard library
and Windows APIs only):
  startup   from launch until the initial backfill of the synthetic tree is stored
  idle      --idle-s seconds with nothing changing (registry polls, liveness, the snapshot)
  burst     --burst signed hook events (A5 ingest) at --burst-rate per second from 4 threads, then 10 s to settle
  backfill  --backfill-files new transcripts of --backfill-records records each, appended at once, until stored
  idle2     60 s after the backfill
CPU is reported as % of ONE core (the stricter number) and of the whole machine. The collector is stopped by its own
signed /shutdown; the sleepers by their pids. Exit 0 when the idle phases are inside the budget, 1 otherwise.
"""

import argparse
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for extra in (ROOT, ROOT / "tests"):  # the synthetic fixture builders live with the tests
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import agents_a2_fixtures as a2  # noqa: E402
import agents_a3d_fixtures as f3  # noqa: E402
import agents_fixtures as fx  # noqa: E402

from core.agents import autostart, channel, hook_ingest, winsec  # noqa: E402

CPU_BUDGET_PCT = 1.0
RAM_BUDGET_MB = 80.0
SAMPLE_S = 5.0
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcde" "fghijklmnopqrstuvwxyz0123456789"


# --- the process meter -----------------------------------------------------------------------------------------------------
class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t), ("PrivateUsage", ctypes.c_size_t)]


class Meter:
    """CPU seconds and memory of one process, by its pid (a handle opened once, closed at the end)."""

    def __init__(self, pid: int):
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.OpenProcess.restype = wintypes.HANDLE
        self.k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        self.k.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        self.handle = self.k.OpenProcess(0x1000 | 0x0010, False, pid)  # QUERY_LIMITED_INFORMATION | VM_READ
        if not self.handle:
            raise OSError("cannot open the collector process")

    def cpu_s(self) -> float:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self.k.GetProcessTimes(self.handle, *[ctypes.byref(t) for t in times]):
            raise OSError("GetProcessTimes failed")
        kernel, user = times[2], times[3]
        return (((kernel.dwHighDateTime << 32) | kernel.dwLowDateTime) +
                ((user.dwHighDateTime << 32) | user.dwLowDateTime)) / 1e7

    def memory(self) -> dict:
        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        if not self.k.K32GetProcessMemoryInfo(self.handle, ctypes.byref(counters), counters.cb):
            raise OSError("K32GetProcessMemoryInfo failed")
        mb = 1024 * 1024
        return {"working_set_mb": counters.WorkingSetSize / mb, "peak_working_set_mb": counters.PeakWorkingSetSize / mb,
                "private_mb": counters.PrivateUsage / mb}

    def close(self) -> None:
        if self.handle:
            self.k.CloseHandle(self.handle)
            self.handle = None


class Phase:
    def __init__(self, name: str, meter: Meter):
        self.name, self.meter = name, meter
        self.t0, self.c0 = time.monotonic(), meter.cpu_s()
        self.samples: list[dict] = []

    def sample(self) -> None:
        self.samples.append(self.meter.memory())

    def end(self, **extra) -> dict:
        self.sample()
        wall, cpu = time.monotonic() - self.t0, self.meter.cpu_s() - self.c0
        ws = [s["working_set_mb"] for s in self.samples]
        private = [s["private_mb"] for s in self.samples]
        return {"phase": self.name, "wall_s": round(wall, 1), "cpu_s": round(cpu, 2),
                "cpu_pct_one_core": round(100 * cpu / wall, 3) if wall else None,
                "cpu_pct_machine": round(100 * cpu / wall / (os.cpu_count() or 1), 4) if wall else None,
                "ram_avg_mb": round(sum(ws) / len(ws), 1), "ram_max_mb": round(max(ws), 1),
                "private_max_mb": round(max(private), 1),
                "peak_working_set_mb": round(self.samples[-1]["peak_working_set_mb"], 1), **extra}


# --- the synthetic tree ---------------------------------------------------------------------------------------------------
def token(n: int, length: int) -> str:
    out = []
    for _ in range(length):
        n, r = divmod(n, 62)
        out.append(ALPHABET[r])
    return "".join(out)


def session_id(n: int) -> str:
    return fx.uid(0x5A7_0000_0000 + n)


def transcript(session: str, records: int, base: int) -> list[dict]:
    """A synthetic session of `records` records: prompts, assistant answers with usage, tool calls and results."""
    out, n, t = [], base, 0.0
    while len(out) < records:
        n += 4
        t += 3.0
        tool_id = "toolu_01" + token(n, 24)
        out.append(fx.user_prompt(n, t, session))
        out.append(fx.assistant(n + 1, t + 0.5, "msg_01" + token(n, 22), [fx.tool_use(tool_id)], stop="tool_use",
                                session=session))
        out.append(fx.tool_result(n + 2, t + 1.0, tool_id, session=session))
        out.append(fx.assistant(n + 3, t + 1.5, "msg_01" + token(n + 1, 22), stop="end_turn", session=session))
    return out[:records]


def build_tree(base: Path, sleepers: list[subprocess.Popen], *, transcripts=30, records=200, live=5, dead=2, desktop=34):
    """`transcripts` transcript files in all: two thirds main sessions, one third subagent files (each with its meta.json,
    under the session folders of the first main sessions), as a real ~/.claude with subagents looks."""
    claude, data = base / "claude", base / "cdata"
    subagents = transcripts // 3
    mains = transcripts - subagents
    for i in range(mains):
        fx.write_jsonl(fx.main_path(claude, session_id(i), project=f"C--synthetic-project-{i % 6}"),
                       transcript(session_id(i), records, i * 100_000))
    for j in range(subagents):
        i = j % mains  # the parent session
        agent = f"a{j:015x}"
        project = f"C--synthetic-project-{i % 6}"
        path = fx.sub_path(claude, agent, session_id(i), project)
        recs = [r | {"isSidechain": True, "agentId": agent} for r in transcript(session_id(i), records // 2, 50_000_000 + j * 10_000)]
        fx.write_jsonl(path, recs)
        fx.write_meta(claude, agent, session_id(i), finished=j % 4 != 0, project=project)
    for i in range(live):  # live sessions: a sleeper child each, so liveness (pid + start time) is real
        proc = subprocess.Popen([getattr(sys, "_base_executable", sys.executable), "-c", "import time; time.sleep(86400)"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sleepers.append(proc)
        state = winsec.process_state(proc.pid)
        proc_start = state[0] if state else None
        a2.write_registry(claude, proc.pid, session_id(i), status="idle", proc_start=proc_start, canaries=False)
    for i in range(dead):
        a2.write_registry(claude, 900_000 + i, session_id(live + i), status="idle", canaries=False)
    for i in range(desktop):
        a2.write_desktop(data, i + 1, session_id(i % mains))
    (base / "antigravity").mkdir(parents=True, exist_ok=True)


def build_agent_mode(base: Path, sessions: int, *, records=200) -> None:
    """A3d: `sessions` agent-mode sessions under base/claude-3p (one .claude each: a transcript, a registry file of a
    process that is not running), an index entry per session, one ledger line per session, and 5 Code-tab entries under
    base/lab (.claude-desktop-lab). Synthetic only."""
    third = base / "claude-3p"
    lines = []
    for i in range(sessions):
        sid, session = f"{0x3D000000 + i:08x}", session_id(500_000 + i)
        root = f3.session_root(third, sid)
        fx.write_jsonl(fx.main_path(root, session, project="C--sessions-synthetic"),
                       transcript(session, records, 70_000_000 + i * 10_000))
        a2.write_registry(root, 800_000 + i, session, status="idle", canaries=False)
        f3.write_index(third, 5000 + i, session)
        lines.append(f3.ledger_line(1_794_900_000_000 + i * 60_000))
    if sessions:
        f3.write_ledger(third, "2026-11-17", lines)
    for i in range(5):
        f3.write_code_tab(base / "lab", 9000 + i, session_id(600_000 + i))


# --- the collector ----------------------------------------------------------------------------------------------------------
def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_collector(base: Path, port: int) -> subprocess.Popen:
    exe = autostart.base_pythonw()
    args = [str(exe), *autostart.ARGUMENTS, "--port", str(port), "--store", str(base / "mc" / "agents" / "events.sqlite3"),
            "--secret-dir", str(base / "mc"), "--claude-dir", str(base / "claude"), "--claude-data-dir", str(base / "cdata"),
            "--claude-3p-dir", str(base / "claude-3p"), "--claude-lab-dir", str(base / "lab")]  # A3d: synthetic too
    env = dict(os.environ)
    env.update({"LOCALAPPDATA": str(base / "localappdata"), "MC_ANTIGRAVITY_DIR": str(base / "antigravity")})
    env.pop("MC_COLLECTOR_PORT", None)
    (base / "localappdata").mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(args, cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def signed(port: int, key: bytes, method: str, path: str, body: bytes | None = None, *, verify=True):
    header = channel.sign_request(key, method, path, body or b"")
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method,
                                     headers={"X-MC-Auth": header, **({"Content-Type": "application/json"} if body else {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - loopback only
            raw, status, proof = response.read(), response.status, response.headers.get(channel.RESPONSE_HEADER)
    except urllib.error.HTTPError as error:
        raw, status, proof = error.read(), error.code, error.headers.get(channel.RESPONSE_HEADER)
        error.close()
    if verify and not channel.verify_response(key, header, status, raw, proof):
        raise RuntimeError("unverified answer")
    return status, json.loads(raw) if raw else None


def wait_health(port: int, key_file: Path, timeout: float = 60.0) -> bytes:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if key_file.exists():
            try:
                key = bytes.fromhex(key_file.read_text(encoding="ascii").strip())
                status, body = signed(port, key, "GET", "/health")
                if status == 200 and "store" in body:
                    return key
            except (OSError, ValueError, RuntimeError):
                pass
        time.sleep(0.25)
    raise RuntimeError("the collector did not come up")


def events(port: int, key: bytes) -> int:
    return signed(port, key, "GET", "/health")[1]["store"]["events"]


def wait_settled(port: int, key: bytes, phase: Phase, *, quiet_s: float = 15.0, timeout: float = 600.0) -> int:
    """Until the stored event count has not changed for quiet_s seconds."""
    last, since, deadline = events(port, key), time.monotonic(), time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1.0)
        phase.sample()
        now = events(port, key)
        if now != last:
            last, since = now, time.monotonic()
        elif time.monotonic() - since >= quiet_s:
            return now
    return last


def burst(port: int, ingest_key: bytes, count: int, live: int, rate: float) -> dict:
    """`count` signed hook events (PreToolUse / PostToolUse pairs) for the live sessions, from 4 threads, at about `rate`
    per second in all (the ingest route allows 40 per second after a burst of 120: a busy multi-agent afternoon)."""
    statuses: dict = {}
    lock = threading.Lock()
    start = time.monotonic()

    def worker(offset: int) -> None:
        for i in range(offset, count, 4):
            delay = start + i / rate - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            pair = i // 2
            event = "PreToolUse" if i % 2 == 0 else "PostToolUse"
            body = {"session_id": session_id(pair % live), "hook_event_name": event, "tool_name": "Bash",
                    "tool_use_id": "toolu_01" + token(10_000_000 + pair, 24)}
            if event == "PostToolUse":
                body["duration_ms"] = 40
            raw = json.dumps(body).encode()
            try:
                status, _ = signed(port, ingest_key, "POST", hook_ingest.ROUTE, raw)
            except (OSError, RuntimeError):
                status = "error"
            with lock:
                statuses[status] = statuses.get(status, 0) + 1

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {str(k): v for k, v in sorted(statuses.items(), key=str)}


def idle(meter: Meter, name: str, seconds: float) -> dict:
    phase = Phase(name, meter)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(min(SAMPLE_S, max(0.0, end - time.monotonic())))
        phase.sample()
    return phase.end()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Measure the collector's CPU and RAM on synthetic data.")
    parser.add_argument("--idle-s", type=float, default=300.0)
    parser.add_argument("--burst", type=int, default=1200)
    parser.add_argument("--burst-rate", type=float, default=35.0, help="hook events per second during the burst")
    parser.add_argument("--backfill-files", type=int, default=40)
    parser.add_argument("--backfill-records", type=int, default=1000)
    parser.add_argument("--json", help="also write the results here")
    parser.add_argument("--keep", action="store_true", help="keep the temp folder (synthetic data only)")
    parser.add_argument("--transcripts", type=int, default=30,
                        help="synthetic transcript files at start: two thirds main sessions, one third subagents with meta.json")
    parser.add_argument("--agent-mode", type=int, default=0,
                        help="A3d: synthetic agent-mode sessions of the enterprise install (Claude-3p), each its own root")
    args = parser.parse_args(argv)

    base = Path(tempfile.mkdtemp(prefix="mc-budget-"))
    sleepers: list[subprocess.Popen] = []
    proc = meter = None
    results: list[dict] = []
    live = 5
    try:
        build_tree(base, sleepers, transcripts=args.transcripts, live=live)
        build_agent_mode(base, args.agent_mode)
        port = free_port()
        launched = time.monotonic()
        proc = start_collector(base, port)
        meter = Meter(proc.pid)
        startup = Phase("startup", meter)
        key = wait_health(port, base / "mc" / "app-secret")
        stored = wait_settled(port, key, startup)
        health = signed(port, key, "GET", "/health")[1]
        results.append(startup.end(events=stored, note="from launch; ends 15 s after the last stored event",
                                   start_pass=health.get("start_pass"), suggestions=health.get("suggestions"),  # A3c
                                   instances=health.get("instances")))  # A3d
        ingest_key = bytes.fromhex((base / "mc" / hook_ingest.TOKEN_FILE).read_text(encoding="ascii").strip())

        results.append(idle(meter, "idle", args.idle_s))

        phase = Phase("burst", meter)
        sent = time.monotonic()
        answers = burst(port, ingest_key, args.burst, live, args.burst_rate)
        send_s = time.monotonic() - sent
        time.sleep(10.0)
        results.append(phase.end(events_sent=args.burst, send_s=round(send_s, 1), answers=answers,
                                 events=events(port, key)))

        phase = Phase("backfill", meter)
        before = events(port, key)
        for i in range(args.backfill_files):
            n = 1000 + i
            fx.write_jsonl(fx.main_path(base / "claude", session_id(n), project="C--synthetic-backfill"),
                           transcript(session_id(n), args.backfill_records, n * 100_000))
        after = wait_settled(port, key, phase)
        results.append(phase.end(lines=args.backfill_files * args.backfill_records, events=after - before,
                                 note="ends 15 s after the last stored event"))

        results.append(idle(meter, "idle2", 60.0))
        status, _ = signed(port, key, "POST", "/shutdown", b"{}")
        proc.wait(timeout=30)
        summary = {"machine_cores": os.cpu_count(), "python": str(autostart.base_pythonw()),
                   "arguments": list(autostart.ARGUMENTS), "collector_exit": proc.returncode,
                   "total_wall_s": round(time.monotonic() - launched, 1), "phases": results}
    finally:
        if meter is not None:
            meter.close()
        for child in ([proc] if proc is not None else []) + sleepers:  # by pid, never by image name
            if child.poll() is None:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)], capture_output=True, check=False)
                child.wait(timeout=30)
        if not args.keep:
            shutil.rmtree(base, ignore_errors=True)

    for row in results:
        print(f"{row['phase']:9s} {row['wall_s']:7.1f} s  cpu {row['cpu_pct_one_core']:7.3f} % of one core "
              f"({row['cpu_pct_machine']:.4f} % of the machine)  ram avg {row['ram_avg_mb']:5.1f} MB "
              f"max {row['ram_max_mb']:5.1f} MB  private max {row['private_max_mb']:5.1f} MB")
    start_pass = results[0].get("start_pass") if results else None
    if isinstance(start_pass, dict):  # A3c: the folder-name start pass (counts and seconds only)
        print(f"start pass: {start_pass.get('files')} transcripts read for a first cwd, {start_pass.get('found')} found, "
              f"{start_pass.get('seconds')} s of slices, done={start_pass.get('done')}; "
              f"suggestions in memory: {results[0].get('suggestions')}")
    instances = results[0].get("instances") if results else None
    if isinstance(instances, dict) and args.agent_mode:  # A3d: what the collector watched (numbers only)
        print(f"enterprise install: {instances.get('claude-code-3p')}")
    if args.json:
        Path(args.json).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    idle_rows = [r for r in results if r["phase"] in ("idle", "idle2")]
    within = all(r["cpu_pct_one_core"] < CPU_BUDGET_PCT for r in idle_rows) and \
        all(r["ram_max_mb"] < RAM_BUDGET_MB for r in results)
    print(f"budget (idle CPU < {CPU_BUDGET_PCT} % of one core, RAM < {RAM_BUDGET_MB:.0f} MB in every phase): "
          f"{'met' if within else 'MISSED'}")
    return 0 if within else 1


if __name__ == "__main__":
    sys.exit(main())
