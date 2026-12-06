"""Stage 4 HC-lag: summarise the agents change-notice diagnostics in a backend.log (docs/briefs/s4-hc-lag-report.md).

    python tools/agents_stream_diag.py [backend.log ...]

With no argument it reads %LOCALAPPDATA%\\local.missioncontrol.dashboard\\logs\\backend.log (the app's log). Read-only: it
opens each file for reading and prints counts only. It reads only the lines core/agents/stream_diag.py writes (the
stream's `agents stream diag:` lines and the webview's `agents client diag:` lines), which hold counts, durations and
fixed labels; every other line (the access log included) is skipped and never printed.
"""

from __future__ import annotations

import os
import re
import sys
from collections import Counter
from pathlib import Path

SERVER_PREFIX = "agents stream diag:"  # core/agents/stream_diag.py (the tool does not import the app)
CLIENT_PREFIX = "agents client diag:"
TIME = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
PAIR = re.compile(r"([a-z_]+)=([0-9.]+|[a-z_A-Z]+)")
WARNING = re.compile(r"conn=\d+ (slow write|slow poll|loop woke|poll failed)")
SERVER_SUMS = ("polls", "computed", "written", "pings", "errors", "slow_writes")
SERVER_MAXES = ("poll_max_s", "late_max_s", "write_max_s")
CLIENT_SUMS = ("notices", "pings", "refetches", "deferred", "fetch_ok", "fetch_aborted", "fetch_failed", "fetch_slow",
               "opens",
               "errors", "tickets", "ticket_failures", "watchdog")
STATES = {0: "connecting", 1: "open", 2: "closed", 3: "none"}


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def summarise(lines) -> dict:
    server = {name: 0 for name in SERVER_SUMS} | {name: 0.0 for name in SERVER_MAXES}
    server |= {"connections": 0, "summaries": 0, "ends": Counter()}
    client = {name: 0 for name in CLIENT_SUMS} | {"reports": 0, "fetch_max_ms": 0, "last_state": None}
    warnings: Counter = Counter()
    first = last = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        if SERVER_PREFIX in line:
            body = line.split(SERVER_PREFIX, 1)[1]
            found = WARNING.search(body)
            if found:
                warnings[found.group(1)] += 1
                continue
            pairs = dict(PAIR.findall(body))
            if pairs.get("phase") == "open":
                server["connections"] += 1
            elif "interval_s" in pairs:
                numbers = {k: _number(v) for k, v in pairs.items()}
                if any(numbers.get(k) is None for k in SERVER_SUMS + SERVER_MAXES):
                    continue
                server["summaries"] += 1
                for k in SERVER_SUMS:
                    server[k] += int(numbers[k])
                for k in SERVER_MAXES:
                    server[k] = max(server[k], numbers[k])
                if pairs.get("phase") != "periodic":
                    server["ends"][pairs.get("phase", "?")] += 1
            else:
                continue
        elif CLIENT_PREFIX in line:
            pairs = dict(PAIR.findall(line.split(CLIENT_PREFIX, 1)[1]))
            numbers = {k: _number(v) for k, v in pairs.items()}
            if any(numbers.get(k) is None for k in CLIENT_SUMS + ("fetch_max_ms", "state")):
                continue
            client["reports"] += 1
            for k in CLIENT_SUMS:
                client[k] += int(numbers[k])
            client["fetch_max_ms"] = max(client["fetch_max_ms"], int(numbers["fetch_max_ms"]))
            client["last_state"] = STATES.get(int(numbers["state"]), "?")
        else:
            continue
        stamp = TIME.match(line)
        if stamp:
            first = first or stamp.group(1)
            last = stamp.group(1)
    return {"server": server, "client": client, "warnings": dict(warnings), "first": first, "last": last}


def verdicts(summary: dict) -> list[str]:
    s, c = summary["server"], summary["client"]
    out = []
    if not s["summaries"] and not c["reports"]:
        return ["no diagnostics lines: is this the HC-lag build, and was an agents view open for a minute or more?"]
    # (written = handed to the server's transport, not delivered: only the client's count shows a filter holding bytes)
    if s["computed"] > s["written"]:
        out.append(f"the server computed {s['computed'] - s['written']} notices it never finished writing (stuck send)")
    if s["slow_writes"] or summary["warnings"].get("slow write"):
        out.append("some writes took over 1 s: the socket was not being read (client busy, or something in between)")
    if s["errors"]:
        out.append(f"{s['errors']} store polls failed (the stream went on; see the 'poll failed' type)")
    if s["late_max_s"] > 1.0:
        out.append(f"the server's loop woke up to {s['late_max_s']:.1f} s late: something blocked the event loop")
    if c["reports"]:
        lost = s["written"] - c["notices"]
        if s["written"] and lost > max(2, s["written"] // 10):
            out.append(f"{lost} notices written by the server never reached the page (buffering between them: "
                       "a proxy, a scanner, or a frozen connection)")
        if c["watchdog"]:
            out.append(f"the page found the connection frozen {c['watchdog']} times and opened a new one")
        if c["fetch_aborted"]:
            out.append(f"{c['fetch_aborted']} agents fetches were aborted before their answer arrived")
        if c["fetch_slow"]:
            out.append(f"{c['fetch_slow']} agents fetches took over 1 s (the slowest {c['fetch_max_ms']} ms): longer "
                       "than the time between notices while an agent works, the case the HC-lag fix is for")
    if not out:
        out.append("every hop looks healthy: notices written = received, nothing aborted, no slow writes")
    return out


def render(summary: dict) -> str:
    s, c = summary["server"], summary["client"]
    ends = ", ".join(f"{k} {v}" for k, v in sorted(s["ends"].items())) or "none"
    lines = [
        f"window: {summary['first'] or '?'} .. {summary['last'] or '?'}",
        f"server: {s['connections']} connections opened, {s['summaries']} summary lines, ends: {ends}",
        f"  server wrote {s['written']} notices (computed {s['computed']}), {s['pings']} pings, {s['polls']} polls, "
        f"{s['errors']} poll errors",
        f"  slowest poll {s['poll_max_s']:.3f} s, slowest write {s['write_max_s']:.3f} s, "
        f"loop late at most {s['late_max_s']:.3f} s",
        f"client: {c['reports']} reports, last state {c['last_state'] or '?'}",
        f"  client received {c['notices']} notices and {c['pings']} pings; {c['refetches']} query refetches started, "
        f"{c['deferred']} held behind a running fetch",
        f"  fetches: {c['fetch_ok']} answered, {c['fetch_aborted']} aborted, {c['fetch_failed']} failed, "
        f"{c['fetch_slow']} over 1 s, slowest {c['fetch_max_ms']} ms",
        f"  connection: {c['opens']} opens, {c['errors']} errors, {c['tickets']} tickets "
        f"({c['ticket_failures']} failed), {c['watchdog']} watchdog reconnects",
    ]
    if summary["warnings"]:
        lines.append("warnings: " + ", ".join(f"{k} {v}" for k, v in sorted(summary["warnings"].items())))
    lines.append("reading:")
    lines.extend("  - " + v for v in verdicts(summary))
    return "\n".join(lines)


def default_log() -> Path | None:
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "local.missioncontrol.dashboard" / "logs" / "backend.log" if base else None


def main(argv: list[str]) -> int:
    paths = [Path(a) for a in argv] or [p for p in (default_log(),) if p is not None]
    lines: list[str] = []
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:  # read-only
                lines.extend(handle)
        except OSError:
            print(f"cannot read {path.name}", file=sys.stderr)
            return 2
    print(render(summarise(lines)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
