"""Stage 5.2 U3: the timeline route on the demo server (docs/briefs/s5-2-u3-timeline-cost.md).

POST /api/agents/loops/timeline answers with the shape of the collector's own answer (core/agents/loop_wiring.py
`LoopWiring.timeline`): per loop its versions, approvals, stops and active line, the spend per UTC day from the versions'
costs and each kept run's whole spend. The data is invented and shaped like real use, never only the neat case
(CLAUDE.md §3): three loops over five weeks with several runs each, setup spend charged to no version, a revert, a loop
stopped at its cost cap that never had an approval, a version whose cost was not recorded, a repo whose history outlived
its runs (no name, history incomplete), and a month boundary in the middle (in the Vitest copy, whose "now" is fixed).

Privacy follows the collector: the loop's name is a label (always), its goal only at privacy off (S-3), the repo's name at
off and semi. POST /api/demo/timeline/heavy adds a fourth loop that spent $430 today (the meter past 80 %, for the screen
check), POST /api/demo/timeline/reset takes it away. Nothing is read or written on disk.

It is its own file (not tools/demo_loops.py) so U1 and U3 never edit the same file; demo_server.py adds its routes after
demo_loops' (both at the front of the app's routes, on different paths).

`python tools/demo_timeline.py --write-fixture` writes frontend/src/timeline/__fixtures__/realistic.json (the Vitest copy,
at a fixed "now"); `--check-fixture` says whether it drifted (tests/test_demo_timeline_u3.py runs it).
"""

import hashlib
import json
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PATH = "/api/agents/loops/timeline"
AUTH_HEADER = "X-MC-Auth"
PROOF_HEADER = "X-MC-Auth-Response"
MAX_BODY = 64 * 1024
PRIVACY_LEVELS = ("off", "semi", "full")
DAY = 86400.0
FORMAT = 1  # lineage.FORMAT
FIXTURE = ROOT / "frontend" / "src" / "timeline" / "__fixtures__" / "realistic.json"
FIXTURE_NOW = 1797595200.0  # 2026-12-18 12:00 UTC: five weeks back is 13 Nov, so 1 Dec (a month boundary) is in the middle
HEAVY_USD = 430.0  # the heavy loop's spend today: with the others' spend this month, 86 % to 95 % of the $500 budget
HEAVY_VERSIONS = 20

# Each loop: repo id (synthetic project hash), the newest run's labels, its runs (oldest first) and its lineage.
# A run: (start, days ago), its versions (number, days ago, cost or None: not recorded), its whole spend (setup and
# unnumbered tries included) and its stop ((days ago, reason) or None: still running). Approvals and the active line are
# (number, days ago); a number already live before is a revert (the collector's state.changed to active, again). As the
# collector does, the active line repeats the live version (a line each time its record changes, or a run starts from it).
LOOPS = (
    {"repo": "h:c0ffee00c0ffee01", "name": "calendar", "goal": "Schedules your day to match your calendar",
     "repo_name": "mc-loop-calendar",
     "runs": (
         {"key": "cal-a", "start": 34.0, "usd": 3.10, "stop": (27.0, "plateau"),
          "versions": ((1, 33.9, 0.31), (2, 33.0, 0.42), (3, 31.9, 0.38), (4, 31.0, 0.55), (5, 29.9, 0.47),
                       (6, 28.0, None))},
         {"key": "cal-b", "start": 12.0, "usd": 3.99, "stop": None,
          "versions": ((7, 11.9, 0.36), (8, 11.0, 0.41), (9, 10.5, 0.52), (10, 9.0, 0.44), (11, 7.0, 0.39),
                       (12, 5.5, 0.61), (13, 3.0, 0.33), (14, 1.0, 0.48))}),
     "approvals": ((3, 30.0), (9, 10.0), (12, 5.0)),
     "active_line": ((1, 33.95), (3, 29.0), (3, 28.5), (3, 11.95), (9, 9.0), (9, 8.5), (9, 7.5), (12, 4.0),
                     (12, 3.5), (9, 2.0), (9, 1.5))},
    {"repo": "h:c0ffee00c0ffee02", "name": "pipeline", "goal": "Keeps the test pipeline fast", "repo_name": "mc-loop-pipeline",
     "runs": (
         {"key": "pipe-a", "start": 20.0, "usd": 8.00, "stop": (15.0, "cost_cap"),
          "versions": ((1, 19.9, 0.92), (2, 19.2, 1.05), (3, 18.6, 0.97), (4, 18.0, 1.10), (5, 17.0, 0.88),
                       (6, 16.8, 1.01), (7, 16.1, 0.95), (8, 15.4, 0.72))},),
     "approvals": (),
     "active_line": ()},
    {"repo": "h:c0ffee00c0ffee04", "name": "tests", "goal": "Writes tests that catch planted bugs", "repo_name": "mc-loop-tests",
     "runs": (
         {"key": "tests-a", "start": 33.0, "usd": 0.60, "stop": (31.0, "user"),
          "versions": ((1, 32.9, 0.22), (2, 32.0, 0.25))},
         {"key": "tests-b", "start": 26.0, "usd": 1.20, "stop": (24.0, "iterations"),
          "versions": ((3, 25.9, 0.30), (4, 25.5, 0.28), (5, 24.8, 0.31))},
         {"key": "tests-c", "start": 0.5, "usd": 0.45, "stop": None, "versions": ()}),
     "approvals": ((4, 25.0),),
     "active_line": ((1, 32.95), (4, 22.0))},
    # a repo whose runs are gone (only its lineage is on disk): no name, its history marked incomplete, 3 older versions
    # cut from the answer, and a migrated version with no time, no cost and no run recorded
    {"repo": "h:0a1b2c3d4e5f6071", "name": None, "goal": None, "repo_name": None, "orphan": True, "truncated": 3,
     "not_recorded": (2,),
     "runs": ({"key": "old-a", "start": 34.6, "usd": None, "stop": None, "kept": False,
               "versions": ((1, 34.5, 0.20), (2, None, None))},),
     "approvals": (),
     "active_line": ()},
)
# the heavy loop's run is the last ~4 minutes (so its spend is this month's except in a month's first 4 minutes)
HEAVY = {"repo": "h:c0ffee00c0ffee05", "name": "bulk", "goal": "A demo loop that spent a lot today", "repo_name": "mc-loop-bulk",
         "runs": ({"key": "bulk-a", "start": 0.0028, "usd": HEAVY_USD, "stop": (0.0001, "cost_cap"),
                   "versions": tuple((n, 0.0026 - n * 0.0001, HEAVY_USD / HEAVY_VERSIONS)
                                     for n in range(1, HEAVY_VERSIONS + 1))},),
         "approvals": ((5, 0.0015),),
         "active_line": ()}


def run_id(key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"mc-demo-timeline:{key}"))


def version_id(repo: str, number: int) -> str:
    commit = hashlib.sha1(f"{repo}:{number}".encode()).hexdigest()
    tree = hashlib.sha256(f"tree:{repo}:{number}".encode()).hexdigest()
    return f"{commit}:{tree}"


def _loop(spec: dict, now: float, privacy: str) -> tuple[dict, list[dict], dict]:
    """One loop of the answer, its kept runs' spend and its versions' spend per UTC day."""
    at = lambda days: None if days is None else round(now - days * DAY, 3)  # noqa: E731
    repo = spec["repo"]
    approved = {n for n, _ in spec["approvals"]}
    line = [n for n, _ in spec["active_line"]]
    active = line[-1] if line else None
    versions, run_spend, spend = [], [], {}
    for run in spec["runs"]:
        rid = run_id(run["key"])
        kept = run.get("kept", True)
        for number, days, cost in run["versions"]:
            state = ("active" if number == active else "retired" if number in line else
                     "approved" if number in approved else "rejected")
            versions.append({"id": version_id(repo, number), "number": number, "at": at(days), "state": state,
                             "run_id": None if number in spec.get("not_recorded", ()) else rid, "cost_usd": cost})
            if cost:
                day = time.strftime("%Y-%m-%d", time.gmtime(at(days)))
                spend[day] = spend.get(day, 0.0) + cost
        if kept:
            run_spend.append({"repo": repo, "run_id": rid, "usd": run["usd"], "at": at(run["start"])})
    runs = {n: run_id(r["key"]) for r in spec["runs"] for n, _, _ in r["versions"]}
    stops = [{"at": at(r["stop"][0]), "run_id": run_id(r["key"]), "reason": r["stop"][1]}
             for r in spec["runs"] if r["stop"] is not None]
    item = {"repo": repo, "name": spec["name"], "goal": spec["goal"] if privacy == "off" else None,
            "repo_name": spec["repo_name"] if privacy != "full" else None,
            "readable": True, "history_incomplete": bool(spec.get("orphan")),
            "active": version_id(repo, active) if active is not None else None,
            "versions": versions, "versions_total": len(versions) + spec.get("truncated", 0),
            "versions_truncated": spec.get("truncated", 0),
            "approvals": [{"id": version_id(repo, n), "number": n, "run_id": runs[n], "at": at(d)}
                          for n, d in spec["approvals"]],
            "stops": stops,
            "active_line": [{"id": version_id(repo, n), "number": n, "at": at(d)} for n, d in spec["active_line"]]}
    return item, run_spend, spend


def build(now: float, privacy: str = "off", heavy: bool = False) -> dict:
    """The timeline answer at `now` (epoch seconds), as the collector shapes it."""
    specs = sorted([*LOOPS, *((HEAVY,) if heavy else ())], key=lambda s: s["repo"])
    loops, run_spend, spend = [], [], {}
    for spec in specs:
        item, runs, days = _loop(spec, now, privacy)
        loops.append(item)
        run_spend.extend(runs)
        for day, usd in days.items():
            spend[day] = spend.get(day, 0.0) + usd
    run_spend.sort(key=lambda r: r["at"])
    return {"ok": True, "format": FORMAT, "loops": loops,
            "version_spend_by_day": [{"day": d, "usd": round(v, 6)} for d, v in sorted(spend.items())],
            "run_spend": run_spend, "transfer": []}


class DemoTimeline:
    """The demo's timeline state: whether the heavy loop is shown (until the next reset)."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self.heavy = False

    def answer(self, body) -> tuple[int, dict]:
        if not isinstance(body, dict) or set(body) - {"privacy"}:
            return 400, error("The request was not understood.", "invalid request")
        privacy = body.get("privacy", "full")  # the collector's default (loop_wiring._privacy)
        if privacy not in PRIVACY_LEVELS:
            return 400, error("privacy is off, semi or full.", "invalid request")
        with self._lock:
            heavy = self.heavy
        return 200, build(self._clock(), privacy, heavy)

    def set_heavy(self, on: bool) -> None:
        with self._lock:
            self.heavy = on


def error(message: str, code: str) -> dict:
    return {"detail": {"message": message, "error": code}}


def add_timeline_routes(app, demo: DemoTimeline | None = None) -> DemoTimeline:
    """Adds the signed timeline route (demo key) and the heavy/reset routes to `app`, at the front of its routes."""
    from fastapi import Request
    from fastapi.responses import Response
    from core.agents import api as agents_api

    demo = demo or DemoTimeline()
    auth = agents_api.AppAuth(agents_api.DEMO_KEY)
    before = len(app.router.routes)

    def plain(status: int, payload: dict) -> Response:
        return Response(json.dumps(payload).encode(), status_code=status, media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    async def timeline(request: Request):
        values = request.headers.getlist(AUTH_HEADER)
        raw = await request.body()
        target = (request.scope.get("raw_path") or request.scope["path"].encode()).decode("latin-1")
        if len(raw) > MAX_BODY or len(values) != 1 or not auth.verify(values[0], "POST", target, raw):
            return plain(401, error("unauthorized", "unauthorized"))
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            body = None
        status, payload = demo.answer(body)
        out = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        return Response(out, status_code=status, media_type="application/json",
                        headers={PROOF_HEADER: auth.proof(values[0], status, out), "Cache-Control": "no-store"})

    def heavy():
        demo.set_heavy(True)
        return {"ok": True}

    def reset():
        demo.set_heavy(False)
        return {"ok": True}

    app.add_api_route(PATH, timeline, methods=["POST"], include_in_schema=False)
    app.add_api_route("/api/demo/timeline/heavy", heavy, methods=["POST"], include_in_schema=False)
    app.add_api_route("/api/demo/timeline/reset", reset, methods=["POST"], include_in_schema=False)
    added = app.router.routes[before:]  # first match wins: ahead of the real (collector-forwarding) timeline route
    del app.router.routes[before:]
    app.router.routes[0:0] = added
    return demo


def render_fixture() -> str:
    """The Vitest copy's exact text (2-space JSON, the shape prettier keeps): the answer at privacy off, with and
    without the heavy loop, at FIXTURE_NOW."""
    doc = {"now": FIXTURE_NOW, "answer": build(FIXTURE_NOW, "off"), "heavy": build(FIXTURE_NOW, "off", heavy=True)}
    return json.dumps(doc, indent=2) + "\n"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    text = render_fixture()
    if argv == ["--check-fixture"]:
        current = FIXTURE.read_text(encoding="utf-8") if FIXTURE.exists() else ""
        print("realistic.json is up to date" if current == text else
              "frontend/src/timeline/__fixtures__/realistic.json is out of date: run tools/demo_timeline.py --write-fixture")
        return 0 if current == text else 1
    if argv != ["--write-fixture"]:
        print("usage: demo_timeline.py --write-fixture | --check-fixture")
        return 2
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_bytes(text.encode("utf-8"))  # LF endings (frontend files are LF)
    return 0


if __name__ == "__main__":
    sys.exit(main())
