"""Manual soak check: run the V2 server next to V1 and watch it.

Starts the V2 server (the same `uvicorn.run("server:app", ...)` as `python server.py`) as a child process (DASHBOARD_V2_PRUNE unset), polls the ten GET
endpoints every INTERVAL seconds for DURATION seconds, samples the server's memory and threads,
hashes the two deadline files, watches V1 (read-only, through psutil), then stops the server by its
PID with Ctrl+Break. Writes a summary with no task names and no raw JSON.

    .venv\\Scripts\\python tools\\soak_check.py --scratch C:\\scratch\\soak --out docs\\briefs\\step-05-soak.txt

Thread names are not visible from outside a process, so the child is started as
`python tools/soak_check.py --serve`: it runs the same `uvicorn.run("server:app", ...)` and adds one
small daemon thread that writes the names of the live threads to a file. Nothing in server.py or
core/ is touched.

The real deadlines.txt / deadlines_archive.txt are only ever hashed (SHA-256, mtime, size).
"""

import argparse
import hashlib
import itertools
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8000
BASE = f"http://127.0.0.1:{PORT}"
ENDPOINTS = ["/api/health", "/api/weather", "/api/finance", "/api/hn", "/api/news", "/api/system", "/api/pipeline-log", "/api/deadlines", "/api/deadlines/archive"]
WATCHED = ["deadlines.txt", "deadlines.txt.bak", "deadlines_archive.txt"]  # SHA-256 prefix and mtime only (gcp-key.json dropped with W0, 2026-11-22)
MAX_AGE_SECONDS = 150
MAX_MEMORY_GROWTH_MB = 20
MAX_FETCH_THREADS = 4  # one per source (weather, finance, hn, news); a hung source would still hold only its own
PARALLEL_THREAD_ALLOWANCE = 10  # core.hn fetches up to 5 items, then up to 5 descriptions, on short-lived parallel-* threads
MAX_SHUTDOWN_SECONDS = 5
MAX_STREAM_GAP_SECONDS = 20  # the server pings every 15 s when nothing else is sent
MAX_SYSTEM_GAP_SECONDS = 3  # the system source samples every second: a longer gap between two events is a failure
EVENT = re.compile(r"event: (\w+)\nid: (\d+)\ndata: ", re.M)


# ---------------------------------------------------------------- the server child process

def serve(probe_path: str) -> None:
    """Run uvicorn like `uvicorn server:app --port 8000`, plus a thread that records thread names."""
    import uvicorn

    sys.path.insert(0, str(ROOT))
    from server import GRACEFUL_SHUTDOWN_S

    def probe() -> None:
        peak = 0
        while True:
            names = [t.name for t in threading.enumerate()]
            fetch = sum(1 for n in names if n.startswith("fetch-"))
            peak = max(peak, fetch)
            tmp = probe_path + ".part"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump({"total": len(names), "fetch": fetch, "fetch_peak": peak}, handle)
            os.replace(tmp, probe_path)
            time.sleep(0.5)

    threading.Thread(target=probe, name="soak-probe", daemon=True).start()
    sys.path.insert(0, str(ROOT))
    uvicorn.run("server:app", host="127.0.0.1", port=PORT, log_level="info", timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S)


# ---------------------------------------------------------------- sampling

def sha_info(path: Path) -> dict:
    if not path.exists():
        return {"present": False, "sha": None, "mtime_ns": None}
    stat = path.stat()
    return {
        "present": True,
        "sha": hashlib.sha256(path.read_bytes()).hexdigest()[:16],
        "mtime_ns": stat.st_mtime_ns,
    }


def get(path: str) -> tuple[int, dict | None]:
    try:
        with urllib.request.urlopen(BASE + path, timeout=15) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except Exception:
            return exc.code, None
    except Exception:
        return 0, None


def age_seconds(iso: str | None) -> float | None:
    if not iso:
        return None
    then = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return round((datetime.now(timezone.utc) - then).total_seconds(), 1)


def summarize_bodies(bodies: dict) -> dict:
    """Only flags, ages, counts and numbers. Never a task name."""
    out: dict = {}
    weather = bodies.get("/api/weather")
    if weather:
        out["weather"] = {
            "temperature": weather.get("temperature"),
            "condition": weather.get("condition_text"),
            "stale": weather.get("stale"),
            "error": weather.get("error"),
            "age": age_seconds(weather.get("fetched_at")),
        }
    finance = bodies.get("/api/finance")
    if finance:
        tickers = finance.get("tickers", {})
        out["finance"] = {
            "stale": finance.get("stale"),
            "error": finance.get("error"),
            "age": age_seconds(finance.get("fetched_at")),
            "unavailable": sorted(finance.get("unavailable", {})),
            "prices": {s: t.get("price") for s, t in tickers.items()},
            "history_points": {s: len(t.get("history") or []) for s, t in tickers.items()},
            "ticker_stale": sorted(s for s, t in tickers.items() if t.get("stale")),
        }
    log = bodies.get("/api/pipeline-log")
    if log:  # counts and flags only: the log holds real activity text, so no entry (and no error text) is ever kept
        out["pipeline_log"] = {"file_found": log.get("file_found"), "entries": len(log.get("entries", [])),
                               "total": log.get("total"), "truncated": log.get("truncated"), "error": log.get("error") is not None}
    system = bodies.get("/api/system")
    if system:
        out["system"] = {"stale": system.get("stale"), "error": system.get("error"), "age": age_seconds(system.get("fetched_at"))}
    hn = bodies.get("/api/hn")
    if hn:
        out["hn"] = {
            "stale": hn.get("stale"),
            "error": hn.get("error"),
            "age": age_seconds(hn.get("fetched_at")),
            "stories": len(hn.get("stories", [])),
            "with_description": sum(1 for story in hn.get("stories", []) if story.get("description")),
        }
    news = bodies.get("/api/news")
    if news:
        out["news"] = {
            "stale": news.get("stale"),
            "error": news.get("error"),
            "age": age_seconds(news.get("fetched_at")),
            "headlines": len(news.get("headlines", [])),
        }
    tasks = bodies.get("/api/deadlines")
    if tasks:
        out["tasks"] = len(tasks.get("tasks", []))
    archive = bodies.get("/api/deadlines/archive")
    if archive:
        out["archive_entries"] = len(archive.get("entries", []))
    health = bodies.get("/api/health")
    if health:
        out["health_status"] = health.get("status")
        out["stream_subscribers"] = (health.get("stream") or {}).get("subscribers")
        out["prune_enabled"] = (health.get("deadlines") or {}).get("prune_enabled")
    return out


def v1_processes():
    import psutil

    found = []
    for proc in psutil.process_iter(["pid", "cmdline", "name"]):
        cmd = proc.info.get("cmdline") or []
        if proc.pid != os.getpid() and cmd and Path(cmd[-1]).name == "main.py" and "pythonw" in (proc.info["name"] or "").lower():
            found.append(proc)
    return found


def v1_snapshot() -> dict:
    procs = v1_processes()
    if not procs:
        return {"alive": False}
    proc = procs[0]
    try:
        cpu = proc.cpu_percent(interval=2.0)
        return {"alive": True, "pid": proc.pid, "cpu_percent": cpu, "rss_mb": round(proc.memory_info().rss / 1e6, 1),
                "threads": proc.num_threads()}
    except Exception as exc:
        return {"alive": False, "error": type(exc).__name__}


class StreamWatcher(threading.Thread):
    """One /api/stream client kept open for the whole run. Records only counts, versions and timing."""

    def __init__(self):
        super().__init__(name="soak-stream-client", daemon=True)
        self.raw = b""
        self.arrivals: list[float] = []  # monotonic time of every chunk received (events and pings)
        self.system_arrivals: list[float] = []  # ... of every chunk that carried a system event
        self.connected = False
        self.stop = threading.Event()
        self.eof = False

    def run(self) -> None:
        sock = None
        for _ in range(100):  # the server may still be starting
            try:
                sock = socket.create_connection(("127.0.0.1", PORT), timeout=2)
                break
            except OSError:
                time.sleep(0.3)
        if sock is None:
            return
        sock.sendall(b"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n\r\n")
        sock.settimeout(1.0)
        self.connected = True
        self.arrivals.append(time.monotonic())
        while not self.stop.is_set():
            try:
                data = sock.recv(65536)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                self.eof = True
                break
            if not data:
                self.eof = True
                break
            self.raw += data
            self.arrivals.append(time.monotonic())
            if b"event: system" in data:
                self.system_arrivals.append(self.arrivals[-1])
            if self.raw.endswith(b"0\r\n\r\n"):
                self.eof = True
                break
        sock.close()

    def report(self) -> dict:
        text = self.raw.decode("utf-8", errors="replace")
        per_key: dict[str, list[int]] = {}
        for key, version in EVENT.findall(text):
            per_key.setdefault(key, []).append(int(version))
        gaps = [b - a for a, b in zip(self.arrivals, self.arrivals[1:])]
        system_gaps = [b - a for a, b in zip(self.system_arrivals, self.system_arrivals[1:])]
        return {
            "connected": self.connected,
            "events": {k: len(v) for k, v in sorted(per_key.items())},
            "last_version": {k: v[-1] for k, v in sorted(per_key.items())},
            "backwards": sorted(k for k, v in per_key.items() if any(b <= a for a, b in zip(v, v[1:]))),
            "pings": text.count(": ping"),
            "max_gap": round(max(gaps), 1) if gaps else None,
            "system_max_gap": round(max(system_gaps), 1) if system_gaps else None,
            "ended_cleanly": self.raw.endswith(b"0\r\n\r\n"),
        }


def read_probe(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


# ---------------------------------------------------------------- the run

def run(args) -> int:
    import psutil

    scratch = Path(args.scratch).resolve()
    if ROOT in scratch.parents or scratch == ROOT:
        sys.exit("scratch must be outside the repository")
    scratch.mkdir(parents=True, exist_ok=True)
    probe_path = scratch / "threads.json"
    server_log = scratch / "uvicorn.log"
    out_path = Path(args.out)

    watched = [ROOT / name for name in WATCHED]
    hashes_before = {p.name: sha_info(p) for p in watched}
    env = {k: v for k, v in os.environ.items() if k != "DASHBOARD_V2_PRUNE"}
    v1_start = v1_snapshot()
    print(f"V1 at start: {v1_start}", flush=True)

    with open(server_log, "wb") as log:
        child = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--serve", "--probe", str(probe_path)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    pid = child.pid
    ps = psutil.Process(pid)
    print(f"launcher PID {pid}", flush=True)

    watcher = StreamWatcher() if args.stream else None
    if watcher:
        watcher.start()
    samples: list[dict] = []
    started = time.monotonic()
    first_ok = None
    cpu_proc = None  # the server process whose CPU% is sampled each interval
    try:
        count = int(args.duration // args.interval) + 1
        for index in range(count):
            target = started + index * args.interval
            time.sleep(max(0.0, target - time.monotonic()))
            if child.poll() is not None:
                samples.append({"t": round(time.monotonic() - started), "server_exited": child.returncode})
                break
            codes, bodies = {}, {}
            for path in ENDPOINTS:
                code, body = get(path)
                codes[path] = code
                if code == 200:
                    bodies[path] = body
            if first_ok is None and all(c == 200 for c in codes.values()):
                first_ok = index
            probe = read_probe(probe_path)
            ps = server_process(ps)
            try:
                rss = round(ps.memory_info().rss / 1e6, 1)
                os_threads = ps.num_threads()
                if cpu_proc is None or cpu_proc.pid != ps.pid:  # the first reading of a process is meaningless
                    cpu_proc, cpu = ps, None
                    cpu_proc.cpu_percent(interval=None)
                else:
                    cpu = round(cpu_proc.cpu_percent(interval=None), 1)  # % of one core since the previous sample
            except psutil.Error:
                rss, os_threads, cpu = None, None, None
            tmp_files = sorted(p.name for p in ROOT.glob(".deadlines-*.tmp"))
            sample = {
                "t": round(time.monotonic() - started),
                "wall": datetime.now().strftime("%H:%M:%S"),
                "codes": codes,
                "rss_mb": rss,
                "os_threads": os_threads,
                "server_cpu": cpu,
                "py_threads": probe.get("total"),
                "fetch_threads": probe.get("fetch"),
                "fetch_peak": probe.get("fetch_peak"),
                "files": {p.name: sha_info(p) for p in watched},
                "tmp_files": tmp_files,
                **summarize_bodies(bodies),
            }
            samples.append(sample)
            print(f"[{sample['wall']}] t={sample['t']}s codes={sorted(set(codes.values()))} rss={rss} threads={os_threads}", flush=True)
        v1_end = v1_snapshot()
    finally:
        shutdown = stop_server(child)
        if watcher:  # after the server is gone, the client's stream must have ended
            watcher.join(timeout=5)
            watcher.stop.set()

    hashes_after = {p.name: sha_info(p) for p in watched}
    log_text = server_log.read_text(encoding="utf-8", errors="replace")
    summary = build_summary(samples, first_ok, hashes_before, hashes_after, v1_start, v1_end, shutdown, log_text, pid, args,
                            watcher.report() if watcher else None)
    text = format_summary(summary)
    print(text)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8", newline="\n")
    (scratch / "samples.json").write_text(json.dumps(samples), encoding="utf-8")
    return 0 if summary["verdict"]["all_pass"] else 1


def server_process(launcher):
    """The venv's python.exe may be a launcher that starts the real interpreter as a child: measure the leaf."""
    import psutil

    try:
        kids = launcher.children(recursive=True)
    except psutil.Error:
        return launcher
    return kids[-1] if kids else launcher


def stop_server(child) -> dict:
    """Ctrl+Break to this one PID's process group, then wait until it and its children are gone.

    Never by image name. Only a PID this script started is ever signalled.
    """
    import psutil

    if child.poll() is not None:
        return {"seconds": 0.0, "exit_code": child.returncode, "forced": False, "left_running": 0}
    try:
        family = psutil.Process(child.pid).children(recursive=True)
    except psutil.Error:
        family = []
    began = time.monotonic()
    child.send_signal(signal.CTRL_BREAK_EVENT)
    forced = False
    try:
        child.wait(timeout=15)
    except subprocess.TimeoutExpired:
        forced = True
        child.kill()
        child.wait(timeout=10)
    _, alive = psutil.wait_procs(family, timeout=max(0.1, 15 - (time.monotonic() - began)))
    for proc in alive:  # a leftover child of ours (never anything else)
        forced = True
        proc.kill()
    return {"seconds": round(time.monotonic() - began, 2), "exit_code": child.returncode, "forced": forced, "left_running": len(alive)}


def build_summary(samples, first_ok, before, after, v1_start, v1_end, shutdown, log_text, pid, args, stream=None) -> dict:
    live = [s for s in samples if "codes" in s]
    after_ok = live[first_ok:] if first_ok is not None else []
    bad_codes = [(s["t"], {k: v for k, v in s["codes"].items() if v != 200}) for s in after_ok
                 if any(v != 200 for v in s["codes"].values())]
    stale_w = [s for s in after_ok if s.get("weather", {}).get("stale")]
    stale_f = [s for s in after_ok if s.get("finance", {}).get("stale")]
    stale_hn = [s for s in after_ok if s.get("hn", {}).get("stale")]
    stale_news = [s for s in after_ok if s.get("news", {}).get("stale")]
    ages = [a for s in after_ok for a in (s.get("weather", {}).get("age"), s.get("finance", {}).get("age"), s.get("hn", {}).get("age"),
                                          s.get("system", {}).get("age")) if a is not None]
    cpu = [s["server_cpu"] for s in live if s.get("server_cpu") is not None]
    os_thread_counts = [s["os_threads"] for s in live if s.get("os_threads")]
    stale_system = [s for s in after_ok if s.get("system", {}).get("stale")]
    log_errors = [bool(s.get("pipeline_log", {}).get("error")) for s in after_ok]
    log_error_run = max((len(list(run)) for flag, run in itertools.groupby(log_errors) if flag), default=0)
    rss = [s["rss_mb"] for s in live if s.get("rss_mb") is not None]
    tail = max(len(rss) // 10, 1)
    growth = round(sum(rss[-tail:]) / tail - sum(rss[:tail]) / tail, 1) if rss else None
    fetch_peak = max((s.get("fetch_peak") or 0) for s in live) if live else None
    threads = [s["py_threads"] for s in live if s.get("py_threads") is not None]
    changed = [n for n in before if before[n] != after[n]]
    tmp_seen = sorted({n for s in live for n in s["tmp_files"]})
    log_lower = log_text.lower()
    verdict = {
        "all_200_after_first": first_ok is not None and not bad_codes,
        "age_within_150s": bool(ages) and max(ages) <= MAX_AGE_SECONDS,
        "memory_growth_ok": growth is not None and growth < MAX_MEMORY_GROWTH_MB,
        "fetch_threads_ok": fetch_peak is not None and fetch_peak <= MAX_FETCH_THREADS,
        "threads_stable": bool(threads) and max(threads) - min(threads) <= 2 + PARALLEL_THREAD_ALLOWANCE,
        "no_v2_write": not changed and not tmp_seen and "prune" not in log_lower.replace("prune_enabled", ""),
        "shutdown_ok": shutdown["seconds"] < MAX_SHUTDOWN_SECONDS and not shutdown["forced"] and "traceback" not in log_lower,
        "v1_alive": bool(v1_start.get("alive")) and bool(v1_end.get("alive")),
        "pipeline_log_ok": log_error_run <= 1,  # V1's non-atomic rewrite can be caught once, never repeatedly
        "full_duration": bool(live) and live[-1]["t"] >= args.duration - args.interval,
    }
    if stream is not None:
        subscribers = {s.get("stream_subscribers") for s in after_ok[1:]}
        verdict["stream_ok"] = bool(
            stream["connected"] and all(stream["events"].get(key) for key in ("weather", "finance", "hn", "news", "system"))
            and stream["events"].get("system") and stream["system_max_gap"] is not None
            and stream["system_max_gap"] <= MAX_SYSTEM_GAP_SECONDS
            and not stream["backwards"] and stream["max_gap"] is not None and stream["max_gap"] <= MAX_STREAM_GAP_SECONDS
            and stream["ended_cleanly"] and subscribers == {1}
        )
    verdict["all_pass"] = all(verdict.values())
    mid = live[len(live) // 2] if live else {}
    return {
        "pid": pid, "samples": len(live), "first_ok": first_ok, "after_ok": len(after_ok), "bad_codes": bad_codes,
        "stale_weather": len(stale_w), "stale_finance": len(stale_f), "stale_hn": len(stale_hn), "stale_news": len(stale_news), "stale_system": len(stale_system),
        "log_file_found": sorted({str(s["pipeline_log"]["file_found"]) for s in live if "pipeline_log" in s}),
        "log_entries": sorted({s["pipeline_log"]["entries"] for s in live if "pipeline_log" in s}),
        "log_truncated": sorted({str(s["pipeline_log"]["truncated"]) for s in live if "pipeline_log" in s}),
        "log_error_samples": sum(log_errors), "log_error_run": log_error_run,
        "cpu_avg": round(sum(cpu) / len(cpu), 1) if cpu else None, "cpu_max": max(cpu) if cpu else None,
        "threads_avg": round(sum(os_thread_counts) / len(os_thread_counts), 1) if os_thread_counts else None,
        "stale_errors": sorted({str(s.get(k, {}).get("error")) for s in stale_w + stale_f + stale_hn + stale_news
                                for k in ("weather", "finance", "hn", "news") if s.get(k, {}).get("error")}),
        "hn_stories": sorted({s["hn"]["stories"] for s in live if "hn" in s}),
        "hn_with_description": sorted({s["hn"]["with_description"] for s in live if "hn" in s}),
        "news_headlines": sorted({s["news"]["headlines"] for s in live if "news" in s}),
        "news_age_max": max((s["news"]["age"] for s in after_ok if s.get("news", {}).get("age") is not None), default=None),
        "age_max": max(ages) if ages else None, "rss_first": rss[0] if rss else None, "rss_last": rss[-1] if rss else None,
        "rss_min": min(rss) if rss else None, "rss_max": max(rss) if rss else None, "growth": growth,
        "fetch_peak": fetch_peak, "threads_min": min(threads) if threads else None, "threads_max": max(threads) if threads else None,
        "os_threads": sorted({s["os_threads"] for s in live if s.get("os_threads")}),
        "before": before, "after": after, "changed": changed, "tmp_seen": tmp_seen,
        "prune_enabled_seen": sorted({str(s.get("prune_enabled")) for s in live}),
        "tasks": sorted({s.get("tasks") for s in live if s.get("tasks") is not None}),
        "archive": sorted({s.get("archive_entries") for s in live if s.get("archive_entries") is not None}),
        "history": sorted({n for s in live for n in s.get("finance", {}).get("history_points", {}).values()}),
        "v1_start": v1_start, "v1_end": v1_end, "shutdown": shutdown,
        "log_lines": log_text.count("\n"), "log_traceback": "traceback" in log_lower,
        "log_prune_mentions": log_lower.replace("prune_enabled", "").count("prune"),
        "mid": {"wall": mid.get("wall"), "weather": mid.get("weather"), "prices": mid.get("finance", {}).get("prices")},
        "stream": stream, "stream_subscribers_seen": sorted({str(x.get("stream_subscribers")) for x in live}),
        "verdict": verdict,
    }


def format_summary(s: dict) -> str:
    v = s["verdict"]
    mark = lambda ok: "PASS" if ok else "FAIL"
    lines = [
        "V2 soak check (no task names, no raw JSON)",
        f"launcher PID {s['pid']}, {s['samples']} samples, first all-200 sample index {s['first_ok']}",
        "",
        f"[{mark(v['all_200_after_first'])}] every endpoint 200 after the first success; non-200 samples: {s['bad_codes'] or 'none'}",
        f"[{mark(v['age_within_150s'])}] max fetched_at age {s['age_max']} s (limit {MAX_AGE_SECONDS})",
        f"      stale samples: weather {s['stale_weather']}, finance {s['stale_finance']}, hn {s['stale_hn']}, news {s['stale_news']}, system {s['stale_system']}; errors seen: {s['stale_errors'] or 'none'}",
        f"      server process: average CPU {s['cpu_avg']}% of one core (max {s['cpu_max']}%), OS threads average {s['threads_avg']} (counts {s['os_threads']})",
        f"[{mark(v['pipeline_log_ok'])}] pipeline log: file_found {s['log_file_found']}, entries per sample {s['log_entries']}, truncated {s['log_truncated']}; "
        f"samples with a read error {s['log_error_samples']} (longest run {s['log_error_run']}, limit 1)",
        f"      hn stories per sample {s['hn_stories']} (with a description: {s['hn_with_description']}); news headlines {s['news_headlines']}; news age max {s['news_age_max']} s (refreshed every 15 min)",
        f"[{mark(v['memory_growth_ok'])}] memory first {s['rss_first']} MB, last {s['rss_last']} MB, min {s['rss_min']}, max {s['rss_max']}; "
        f"growth (mean of last tenth minus first tenth) {s['growth']} MB (limit {MAX_MEMORY_GROWTH_MB})",
        f"[{mark(v['fetch_threads_ok'])}] fetch-* threads peak {s['fetch_peak']} (limit {MAX_FETCH_THREADS})",
        f"[{mark(v['threads_stable'])}] Python threads min {s['threads_min']} max {s['threads_max']} (includes the probe thread); OS thread counts {s['os_threads']}",
        f"[{mark(v['no_v2_write'])}] deadline files changed during the run: {s['changed'] or 'none'}; .deadlines-*.tmp seen: {s['tmp_seen'] or 'none'}; "
        f"'prune' mentions in server log: {s['log_prune_mentions']}; prune_enabled reported: {s['prune_enabled_seen']}",
        f"[{mark(v['shutdown_ok'])}] shutdown {s['shutdown']['seconds']} s (until the launcher and its children were gone), exit code {s['shutdown']['exit_code']}, forced kill {s['shutdown']['forced']}, "
        f"traceback in log {s['log_traceback']} ({s['log_lines']} log lines)",
        f"[{mark(v['v1_alive'])}] V1 start {s['v1_start']}",
        f"      V1 end   {s['v1_end']}",
        f"[{mark(v['full_duration'])}] ran the full duration",
    ]
    if s["stream"] is not None:
        st = s["stream"]
        lines += [
            f"[{mark(v['stream_ok'])}] stream client: events per key {st['events']}, last versions {st['last_version']}, "
            f"versions went backwards for {st['backwards'] or 'no key'}, pings {st['pings']}, longest gap between chunks "
            f"{st['max_gap']} s (limit {MAX_STREAM_GAP_SECONDS}), longest gap between system events {st['system_max_gap']} s (limit {MAX_SYSTEM_GAP_SECONDS}), health subscribers seen {s['stream_subscribers_seen']}, "
            f"stream ended cleanly at shutdown {st['ended_cleanly']} (server shutdown {s['shutdown']['seconds']} s with it connected)",
        ]
    lines += [
        "",
        f"task counts seen {s['tasks']}, archive entry counts seen {s['archive']}, history point counts seen {s['history']}",
        "deadline files (SHA-256 prefix, mtime_ns):",
    ]
    for name in s["before"]:
        b, a = s["before"][name], s["after"][name]
        lines.append(f"  {name}: before {b['sha']} {b['mtime_ns']} / after {a['sha']} {a['mtime_ns']}")
    lines += [
        "",
        f"comparison moment {s['mid']['wall']}: weather {s['mid']['weather']}; prices {s['mid']['prices']}",
        "",
        f"OVERALL: {'PASS' if v['all_pass'] else 'FAIL'}",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--serve", action="store_true", help="internal: run the server child process")
    parser.add_argument("--probe", default="threads.json", help="internal: where the child writes thread names")
    parser.add_argument("--scratch", help="directory outside the repo for the server log and raw samples")
    parser.add_argument("--out", default=str(ROOT / "docs" / "briefs" / "step-05-soak.txt"))
    parser.add_argument("--duration", type=float, default=900)
    parser.add_argument("--interval", type=float, default=30)
    parser.add_argument("--stream", action="store_true", help="keep one /api/stream client open during the run")
    args = parser.parse_args()
    if args.serve:
        serve(args.probe)
        return 0
    if not args.scratch:
        parser.error("--scratch is required")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
