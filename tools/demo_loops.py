"""Stage 5.1 C6: the loop routes on the demo server, answered from the fixtures (docs/briefs/s5-c6-loop-ui.md).

The fixtures are frontend/src/loops/__fixtures__/loops.json, made by tools/gen_loop_fixtures.py with the real loop runner
(core/agents/loop_runner.py), so the view models served here are the runner's own. Every request is signed with the demo
key and every answer carries the response proof, like the other /api/agents/* routes. Nothing is launched, no repo is
read and nothing is written to disk: a decision, a stop or a launch only changes this process's memory, and
POST /api/demo/loops/reset puts the fixtures back (the e2e's clean-up). 5.2 D6: POST /api/demo/loops/detail-only adds
the loop-page-only fixtures (the generator's DETAIL_ONLY: the sliced loop, the hygiene loop) to the list until the next
reset, so a browser test can open them; the list tests' counts never see them. A decision updates the story, the chart point
and the list row together (`decide`), but the feed and the tries stay as the fixture has them: only the runner can say
what comes after an approval.

The routes are put at the FRONT of the app's routes, so on the demo server they win over the real loop routes C5b adds
under the same paths (the demo has no loop runner behind them). The real server never calls add_loop_routes.

Feed times are rebased to "now" on every answer, so "4 min ago" stays true however long the demo has run.
"""

import copy
import hashlib
import json
import secrets
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = ROOT / "frontend" / "src" / "loops" / "__fixtures__" / "loops.json"
PREFIX = "/api/agents/loops"
AUTH_HEADER = "X-MC-Auth"
PROOF_HEADER = "X-MC-Auth-Response"
MAX_BODY = 64 * 1024
PREPARE_TTL_S = 300
NEXT_ACTIONS = ("changed_input", "changed_data", "changed_task", "ran_again", "stopped", "nothing")  # loop_gates (a test)

# the launch repos guided setup offers (synthetic project hashes; the same values the Vitest fixtures use)
REPO_CAL, REPO_PIPE, REPO_BROKEN = "h:c0ffee00c0ffee01", "h:c0ffee00c0ffee02", "h:c0ffee00c0ffee03"
PIN_NEW, PIN_OLD = "1" * 40, "2" * 40
LOOP_WALL_S = 4 * 3600
DEMO_RERUNS = 3  # loop_runner.K_RERUNS (the pin's "reruns"; test_loops_rg checks they agree)
BOUNDS = {"iterations": [1, 50], "best_of": [1, 3], "cost_cap_usd": [0.5, 200], "plateau": [1, 20], "repeats": [1, 3]}
MODELS = {"proposer": ["sonnet", "opus", "haiku"], "eval": ["haiku", "sonnet"]}
REPOS = {
    REPO_CAL: {"name": "mc-loop-calendar", "loop_name": "calendar", "goal": "Schedules your day to match your calendar", "noun": "day", "noun_plural": "days",
               "runs_candidate_code": False, "models": {"proposer": "sonnet", "eval": "haiku"},
               "defaults": {"iterations": 10, "best_of": 1, "cost_cap_usd": 8.0, "plateau": 4, "repeats": 1},
               "files": [("immutable/eval.py", 8412), ("immutable/ics.py", 5120), ("immutable/model_call.py", 2001),
                         ("loop.json", 612)],
               "changed": ["immutable/eval.py"], "setup_cost": 0.45,
               # RG: split sizes, per-run estimates (haiku, $0.004 an item) and a headroom an earlier run measured
               "splits": {"practice": 60, "check": 30, "unseen": 12},
               "estimates": {"propose": 0.30, "practice": 0.24, "check": 0.12, "unseen": 0.048},
               "headroom": {"low": 0.3, "high": 0.7, "share": 0.64, "state": "inside"},
               # s5-loops-list: the mc-loop/active tip the options route reports (the approved fixture run's version 2)
               "approved": {"commit": "a" * 40, "version": 2, "unseen": 0.68}},
    REPO_PIPE: {"name": "mc-loop-pipeline", "loop_name": "pipeline", "goal": "Writes small dashboard steps that pass their hidden tests",
                "noun": "task", "noun_plural": "tasks", "runs_candidate_code": True, "models": {"proposer": "sonnet", "eval": "haiku"},
                "defaults": {"iterations": 10, "best_of": 1, "cost_cap_usd": 25.0, "plateau": 4, "repeats": 1},
                "files": [("immutable/grade.py", 6210), ("immutable/tasks.json", 14002), ("loop.json", 701)],
                "changed": None, "setup_cost": 1.20,
                "splits": {"practice": 16, "check": 8, "unseen": 4},
                "estimates": {"propose": 0.30, "practice": 0.064, "check": 0.032, "unseen": 0.016},
                "headroom": {"low": 0.3, "high": 0.7, "share": None, "state": None},
                "approved": None},
}
BROKEN = {"id": REPO_BROKEN, "name": "notes", "goal": None, "noun_plural": None,
          "problem": "No loop.json at the newest commit: this repo is not a loop."}


def load_fixtures(path: Path = FIXTURES) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def rebased(detail: dict, fixture_now: float, now: float) -> dict:
    """The detail with every feed time moved by (now - the fixture's own now)."""
    out = copy.deepcopy(detail)
    shift = now - fixture_now
    for line in out.get("feed", []):
        line["at"] = round(line["at"] + shift, 3)
    return out


def money(x: float) -> str:
    return f"${x:,.2f}"


def hours(seconds: int) -> str:
    return f"{seconds // 3600} h" if seconds % 3600 == 0 else f"{seconds / 3600:.1f} h"


class DemoLoops:
    """The demo's loops in memory: the fixtures, plus what decisions and stops changed since the last reset."""

    def __init__(self, fixtures: dict | None = None, clock=time.time):
        self._source = fixtures if fixtures is not None else load_fixtures()
        self._clock = clock
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.loops = copy.deepcopy(self._source["loops"])
            # 5.2 LX3: the approved run's activity list holds the earlier run too (realistic_detail)
            for entry in self.loops.values():
                if entry.get("key") == "approved":
                    entry["detail"] = realistic_detail(entry["detail"])
            self.rows = copy.deepcopy(self._source["list"])
            self.prepared: dict[str, dict] = {}  # id -> what a commit may do (single use, PREPARE_TTL_S)
            self.launched: list[dict] = []  # launch requests approved since the reset (nothing is started)
            # 5.2 D3: the going-live state of each fixture run whose card was approved (in memory, like the rest)
            self.promotions = {rid: demo_promotion(e) for rid, e in self._source["loops"].items()
                               if e.get("key") == "approved"}
            # 5.2 D4: what the user did next after each piece of advice (advice id -> {action, at}), in memory
            self.next_actions: dict[str, dict] = {}
            # 5.3 FX1: the loop state file reads as unreadable (POST /api/demo/loops/state-unreadable), until a reset
            self.state_unreadable = False
            # s5-loops-list fix round L5: a run that had ended in the fixtures moves with one shared clock (the newest
            # running run's), so the older runs keep their days-earlier dates; a running run is moved on its own
            ended = [e for e in self._source["loops"].values() if e["detail"]["status"] == "stopped"]
            running = [e["now"] for e in self._source["loops"].values() if e["detail"]["status"] != "stopped"]
            shared = max(running) if running else max((e["now"] for e in ended), default=0.0)
            self._reference = {rid: shared if e["detail"]["status"] == "stopped" else e["now"]
                               for rid, e in self._source["loops"].items()}

    def show_trust(self) -> bool:
        """5.2 UV: the realistic loop (the approved calendar run) with its trust parts busy, until the next reset: its
        approved version in a shadow test that is still running, two A/B answers, declared slices with two weak in the
        newest scored version, the looks past the warning point and versions that cost differently per run (see
        trust_extras). False when there is no approved run, or its approved version is no longer waiting."""
        with self._lock:
            rid, state = next(iter(self.promotions.items()), (None, None))
            if state is None:
                return False
            target = next((v for v in state["versions"] if v["state"] == "approved"), None)
            if target is None:  # it already went live (or was put back) in this demo session
                return False
            target["state"] = "shadow"
            state["shadow"] = {"target": target["id"], "number": target["number"], "batch": 1, "items": 40,
                               "needed": 12, "margin": 0.03, "cost_cap_usd": 0.6, "spent_usd": 0.14, "step": "active"}
            state["ab_results"] = trust_ab_results()
            detail = self.loops[rid]["detail"]
            detail.update(trust_extras(detail))
            return True

    def show_detail_only(self) -> int:
        """5.2 D6: every fixture run the list leaves out gets its row (the collector's own mapping, loop_wiring.list_item,
        at privacy off), newest first, until the next reset. How many were added."""
        from core.agents.loop_wiring import list_item
        with self._lock:
            listed = {r["run_id"] for r in self.rows}
            added = [list_item(e["detail"], "off") for rid, e in self.loops.items() if rid not in listed]
            self.rows = sorted([*self.rows, *added], key=lambda r: r.get("started_at") or 0.0, reverse=True)
            return len(added)

    # --- reads -----------------------------------------------------------------------------------------------------------
    def show_state_unreadable(self) -> None:
        """5.3 FX1: until the next reset, the list says what the collector says while its loop state file can't be
        read (loop_wiring.STATE_UNREADABLE_LINE, the one home of the sentence)."""
        with self._lock:
            self.state_unreadable = True

    def list(self) -> dict:
        from core.agents.loop_wiring import STATE_UNREADABLE_LINE
        with self._lock:
            return {"loops": copy.deepcopy(self.rows),
                    "state_note": STATE_UNREADABLE_LINE if self.state_unreadable else None}

    def detail(self, run_id: str) -> dict | None:
        with self._lock:
            entry = self.loops.get(run_id)
            if entry is None:
                return None
            reference = self._reference.get(run_id, entry["now"])
            detail = rebased(entry["detail"], reference, self._clock())
            state = self.promotions.get(run_id)
            if state is not None:
                detail["promotion"] = promotion_view(state)
                # 5.2 D5: the repo's A/B comparisons; LXd: the run start moved like the feed's times
                started = detail.get("started_at")
                moved = None if started is None else round(started + self._clock() - reference, 3)
                detail["ab"] = ab_view(state, moved)
            detail["outer"] = self._outer(run_id, detail)
            return detail

    def _outer(self, run_id: str, detail: dict) -> dict:
        """5.2 D4: the run's recorded advice as the collector serves it (every piece shown is recorded at once here)."""
        advice = [{"advice_id": a["id"], "run_id": run_id, "sentence": a["sentence"], "numbers": dict(a["numbers"]),
                   "moves": list(a["moves"]), "at": entry_at,
                   "action": self.next_actions.get(a["id"], {}).get("action"),
                   "action_at": self.next_actions.get(a["id"], {}).get("at")}
                  for a in detail["story"].get("advice", []) for entry_at in [detail["started_at"]]]
        ceilings = [{"run_id": run_id, "check": c["check"], "status": c["status"], "score": c["score"],
                     "item_mean": c["item_mean"], "at": detail["started_at"]} for c in detail["chart"].get("ceilings", [])
                    if c["status"] != "waiting"]
        return {"recorded": True, "ceilings": ceilings, "advice": advice, "actions": list(NEXT_ACTIONS)}

    def next_action(self, body: dict) -> tuple[int, dict]:
        """5.2 D4: POST {run_id, advice_id, action}: one word from the fixed list, once per piece of advice."""
        if not isinstance(body, dict) or set(body) != {"run_id", "advice_id", "action"}:
            return 400, error("The request was not understood.", "invalid request")
        if body["action"] not in NEXT_ACTIONS:
            return 400, error("That is not one of the fixed next steps.", "not an option")
        with self._lock:
            entry = self.loops.get(body["run_id"])
            if entry is None:
                return 404, error("No such loop.", "unknown loop")
            ids = {a["id"] for a in entry["detail"]["story"].get("advice", [])}
            if body["advice_id"] not in ids:
                return 404, error("That advice is not in this loop run's history.", "unknown advice")
            if body["advice_id"] in self.next_actions:
                return 409, error("What you did next after that advice is already recorded.", "already recorded")
            self.next_actions[body["advice_id"]] = {"action": body["action"], "at": self._clock()}
        return 200, {"ok": True, "run_id": body["run_id"], "advice_id": body["advice_id"], "action": body["action"]}

    def options(self) -> dict:
        # s5-loops-list: like the collector, the name is loop.json's (not the repo's), and the approved version is sent
        # 5.3 FX1: while the state reads as unreadable, every repo carries the collector's refusal, as options does then
        from core.agents.loop_wiring import STATE_UNREADABLE
        with self._lock:  # (read as list() reads it)
            problem = STATE_UNREADABLE if self.state_unreadable else None
        repos = [{"id": rid, "name": r["loop_name"], "goal": r["goal"], "noun_plural": r["noun_plural"],
                  "problem": problem, "approved": copy.deepcopy(r["approved"])} for rid, r in REPOS.items()]
        return {"ok": True, "repos": [*repos, dict(BROKEN)], "bounds": BOUNDS, "models": MODELS,
                "loop_wall_s": LOOP_WALL_S}

    def pin(self, body: dict) -> tuple[int, dict]:
        repo = REPOS.get(body.get("repo"))
        commit = body.get("commit", PIN_NEW)
        if repo is None:
            return 400, error("That repo is not a loop.", "unknown repo")
        if commit not in (PIN_NEW, PIN_OLD):
            return 400, error("That commit is not one the pin may name.", "unknown commit")
        first = repo["changed"] is None
        return 200, {
            "ok": True, "repo": body["repo"],
            "commits": [{"commit": PIN_NEW, "age_s": 3600}] + ([] if first else [{"commit": PIN_OLD, "age_s": 3 * 86400}]),
            "commit": commit, "last_pin": None if first else PIN_OLD,
            "files": [{"path": p, "size": s, "author_date": "2026-11-21"} for p, s in repo["files"]],
            "changed": None if first else ([] if commit == PIN_OLD else list(repo["changed"])),
            "loop": {"goal": repo["goal"], "noun_plural": repo["noun_plural"],
                     "runs_candidate_code": repo["runs_candidate_code"], "models": repo["models"],
                     "splits": repo["splits"], "direction": "max"},
            "defaults": repo["defaults"], "estimates": repo["estimates"], "headroom": repo["headroom"],
            "reruns": DEMO_RERUNS,
        }

    # --- prepare and commit ----------------------------------------------------------------------------------------------
    def _remember(self, kind: str, what: dict) -> tuple[str, str]:
        key, nonce = str(uuid.uuid4()), secrets.token_hex(16)
        with self._lock:
            now = self._clock()
            self.prepared = {k: v for k, v in self.prepared.items() if v["until"] > now}
            self.prepared[key] = {"kind": kind, "nonce": nonce, "until": now + PREPARE_TTL_S, **what}
        return key, nonce

    def _take(self, kind: str, key, nonce, signature) -> dict | None:
        """The prepared action (removed: single use), or None for an unknown, used, expired or mismatched one. The demo
        takes any non-empty signature: its Hello stand-in signs nothing real, and nothing real is started here."""
        with self._lock:
            got = self.prepared.get(key) if isinstance(key, str) else None
            if (got is None or got["kind"] != kind or got["nonce"] != nonce or got["until"] <= self._clock()
                    or not isinstance(signature, str) or not signature):
                return None
            return self.prepared.pop(key)

    def prepare_launch(self, body: dict) -> tuple[int, dict]:
        repo = REPOS.get(body.get("repo"))
        if repo is None:
            return 400, error("That repo is not a loop.", "unknown repo")
        try:
            iterations, best_of, plateau = (int(body["iterations"]), int(body["best_of"]), int(body["plateau"]))
            cap = float(body["cost_cap_usd"])
            proposer, judge = body["models"]["proposer"], body["models"]["eval"]
            repeats = body.get("repeats", 1)
        except (KeyError, TypeError, ValueError):
            return 400, error("The request is missing a value.", "invalid body")
        within = type(repeats) is int and all(BOUNDS[k][0] <= v <= BOUNDS[k][1] for k, v in
                                              (("iterations", iterations), ("best_of", best_of), ("plateau", plateau),
                                               ("cost_cap_usd", cap), ("repeats", repeats)))
        if not within or proposer not in MODELS["proposer"] or judge not in MODELS["eval"] \
                or body.get("pin") not in (PIN_NEW, PIN_OLD):
            return 400, error("A value is out of bounds.", "invalid body")
        changed = repo["changed"]
        lines = [
            f"First step: score the starting version (3 times in all on check {repo['noun_plural']}, to measure "
            f"the noise); these cost model calls (about {money(repo['setup_cost'])}).",
            "Template: loop-run",
            f"Repository: {repo['name']}",
            f"Grader pin: {body['pin']}",
            ("Grader changed since the last approved pin: none" if changed is not None and body["pin"] == PIN_OLD else
             f"Grader changed since the last approved pin: {len(changed)} {'file' if len(changed) == 1 else 'files'} "
             f"({', '.join(changed)})" if changed else
             f"First pin of this loop: {len(repo['files'])} grader files"),
            f"Model: writer {proposer}, grader {judge}",
            f"Limits: {iterations} tries, best of {best_of}, cost cap {money(cap)}, stop after {plateau} versions in a "
            f"row are rejected by the rules, {hours(LOOP_WALL_S)}",
        ]
        e = repo["estimates"]
        unseen = f"unseen {repo['noun_plural']}"
        noun = repo["noun"]  # RG review L2: the collector's own sentences (loop_wiring.launch_summary)
        nouns = repo["noun_plural"]
        lines.append(f"Setup, first: score version 1 once on the practice {nouns}, 3 times on the check {nouns} (to "
                     f"measure the noise) and {'once' if repeats == 1 else f'{repeats} times'} on the {unseen}")  # C9
        lines.append(f"Runs per version: {repeats} on the {unseen}" + (  # C9 U-11, U-13: the collector's words
            f" (the starting version too); each {noun}'s score is its average, and the {noun}-by-{noun} check is "
            f"added" if repeats > 1 else ""))
        if repeats > 1 and repo["splits"]["unseen"] < 5:
            lines.append(f"Warning: only {repo['splits']['unseen']} {unseen}, so the {noun}-by-{noun} check can never "
                         f"pass (it needs at least 5)")
        per_try = best_of * (e["propose"] + e["practice"] + e["check"]) + repeats * e["unseen"]
        setup = e["practice"] + 3 * e["check"] + repeats * e["unseen"]
        lines.append(f"Cost estimate (list prices): setup about {money(setup)}; each try at most about {money(per_try)}, of which "
                     f"{money(repeats * e['unseen'])} is the {unseen} ({repeats} x {money(e['unseen'])})")
        if repo["runs_candidate_code"]:
            lines.append("Runs code: yes, the agent's code runs in the sandbox to be graded")
        summary = "\n".join(lines)
        key, nonce = self._remember("launch", {"request": {**body, "summary": summary}})
        return 200, {"ok": True, "launch_id": key, "nonce": nonce, "summary": summary,
                     "summary_sha256": hashlib.sha256(summary.encode()).hexdigest(), "expires_in_s": PREPARE_TTL_S,
                     "may_run_commands": repo["runs_candidate_code"], "presence": True}

    def commit_launch(self, body: dict) -> tuple[int, dict]:
        got = self._take("launch", body.get("launch_id"), body.get("nonce"), body.get("signature"))
        if got is None:
            return 409, error("That approval is no longer valid: prepare it again.", "stale prepare")
        with self._lock:
            self.launched.append(got["request"])  # remembered only; the demo starts nothing
        return 200, {"ok": True}

    def prepare_card(self, body: dict) -> tuple[int, dict]:
        decision = body.get("decision")
        with self._lock:
            entry = self.loops.get(body.get("run_id"))
            card = None if entry is None else entry["detail"]["card"]
        if decision not in ("approve", "turn_down") or card is None or card.get("id") != body.get("card_id"):
            return 409, error("That card is not waiting any more.", "no card")
        detail = entry["detail"]
        summary = card_summary(detail, card, decision)
        key, nonce = self._remember("card", {"run_id": body["run_id"], "card_id": card["id"], "decision": decision})
        return 200, {"ok": True, "prepare_id": key, "nonce": nonce, "summary": summary,
                     "summary_sha256": hashlib.sha256(summary.encode()).hexdigest(), "expires_in_s": PREPARE_TTL_S,
                     "presence": True, "purpose": "mc-card-v1"}  # (5.2 FX2, D9 S-L1: the app requires a card's purpose)

    def commit_card(self, body: dict) -> tuple[int, dict]:
        got = self._take("card", body.get("prepare_id"), body.get("nonce"), body.get("signature"))
        if got is None:
            return 409, error("That approval is no longer valid: prepare it again.", "stale prepare")
        with self._lock:
            entry = self.loops.get(got["run_id"])
            card = None if entry is None else entry["detail"]["card"]
            if card is None or card.get("id") != got["card_id"]:
                return 409, error("That card is not waiting any more.", "no card")
            row = self._row(got["run_id"])
            decide(entry["detail"], row, card, got["decision"] == "approve")
        return 200, {"ok": True}

    def stop(self, body: dict) -> tuple[int, dict]:
        with self._lock:
            entry = self.loops.get(body.get("run_id"))
            if entry is None:
                return 404, error("No such loop.", "unknown loop")
            detail = entry["detail"]
            if detail["status"] != "stopped":
                detail["status"], detail["stop_reason"] = "stopped", "user"
                row = self._row(body["run_id"])
                if row is not None:
                    row["status"], row["stop_reason"] = "stopped", "user"
        return 200, {"ok": True}

    def _row(self, run_id: str) -> dict | None:
        return next((r for r in self.rows if r["run_id"] == run_id), None)

    # --- 5.2 D3: go-live, shadow, revert (each its own Hello purpose; the demo's shadow ends at once) --------------------
    def _promotion_of(self, repo) -> tuple[str, dict] | tuple[None, None]:
        return next(((rid, s) for rid, s in self.promotions.items() if s["repo"] == repo), (None, None))

    def prepare_promotion(self, body: dict) -> tuple[int, dict]:
        action, target = body.get("action"), body.get("target")
        if set(body) - {"repo", "action", "target", "privacy"} or action not in PROMOTE_PURPOSES:
            return 400, error("The request was not understood.", "invalid request")
        with self._lock:
            _rid, state = self._promotion_of(body.get("repo"))
            if state is None:
                return 404, error("No such loop repository.", "unknown repo")
            if state["shadow"] is not None:
                return 409, error("A shadow is running on this repository: wait for it, or end it early.",
                                  "shadow running")
            offered = [c for c in state["versions"] if c["state"] == ("retired" if action == "revert" else "approved")
                       and (action != "revert" or c["was_active"])]
            version = next((c for c in offered if c["id"] == target), None)
            if version is None:
                return 409, error("That version is not an option now. Nothing was changed.", "not an option")
            active = next((c for c in state["versions"] if c["state"] == "active"), None)
            summary = promotion_summary(action, version, active, state)
        key, nonce = self._remember("promotion", {"repo": body["repo"], "action": action, "target": target,
                                                  "active": None if active is None else active["id"]})
        return 200, {"ok": True, "prepare_id": key, "nonce": nonce, "summary": summary,
                     "summary_sha256": hashlib.sha256(summary.encode()).hexdigest(), "expires_in_s": PREPARE_TTL_S,
                     "presence": True, "purpose": PROMOTE_PURPOSES[action], "action": action}

    def commit_promotion(self, body: dict) -> tuple[int, dict]:
        got = self._take("promotion", body.get("prepare_id"), body.get("nonce"), body.get("signature"))
        if got is None:
            return 409, error("That was not prepared, or was already used.", "unknown promotion")
        with self._lock:
            _rid, state = self._promotion_of(got["repo"])
            versions = {c["id"]: c for c in state["versions"]}
            active = next((c for c in state["versions"] if c["state"] == "active"), None)
            if (None if active is None else active["id"]) != got["active"]:
                return 409, error("The active version changed since the summary was shown. Nothing was changed: "
                                  "prepare it again.", "stale")
            target = versions[got["target"]]
            if got["action"] == "shadow":  # the demo has no fresh items to score: it ends at once, no worse
                state["result"][target["id"]] = {"items": 40, "needed": 12, "margin": 0.03, "spent_usd": 0.32,
                                                 "verdict": "no_worse", "mean_diff": 0.012, "lower": -0.008}
                state["batch"] += 1
            else:
                if active is not None:
                    active["state"] = "retired"
                target["state"], target["was_active"] = "active", True
            now = next((c["id"] for c in state["versions"] if c["state"] == "active"), None)
        return 200, {"ok": True, "action": got["action"], "target": got["target"], "active": now, "ref": "ok"}

    def stop_shadow(self, body: dict) -> tuple[int, dict]:
        with self._lock:
            _rid, state = self._promotion_of(body.get("repo"))
            if state is None or state["shadow"] is None:
                return 409, error("No shadow is running on this repository.", "no shadow")
            state["shadow"] = None
            for v in state["versions"]:  # 5.2 UV: the version in its shadow test waits again, approved
                if v["state"] == "shadow":
                    v["state"] = "approved"
        return 200, {"ok": True, "repo": body["repo"], "status": "ended_early"}


    # --- 5.2 D5: A/B (its own Hello purpose; the demo's A/B ends at once with a fixed answer) ---------------------------
    def prepare_ab(self, body: dict) -> tuple[int, dict]:
        if not isinstance(body, dict) or set(body) - {"repo", "a", "b", "split", "privacy"} \
                or not {"repo", "a", "b", "split"} <= set(body) or body["split"] not in AB_SPLIT_WORDS \
                or body["a"] == body["b"]:
            return 400, error("The request was not understood.", "invalid request")
        with self._lock:
            _rid, state = self._promotion_of(body.get("repo"))
            if state is None:
                return 404, error("No such loop repository.", "unknown repo")
            versions = {v["id"]: v for v in state["versions"]}
            if body["a"] not in versions or body["b"] not in versions:
                return 409, error("Pick two different versions from this loop's history. Nothing was started.",
                                  "not an option")
            active = next((c for c in state["versions"] if c["state"] == "active"), None)
            summary = ab_summary(versions[body["a"]], versions[body["b"]], body["split"], active)
        key, nonce = self._remember("ab", {"repo": body["repo"], "a": body["a"], "b": body["b"],
                                           "split": body["split"]})
        return 200, {"ok": True, "prepare_id": key, "nonce": nonce, "summary": summary,
                     "summary_sha256": hashlib.sha256(summary.encode()).hexdigest(), "expires_in_s": PREPARE_TTL_S,
                     "presence": True, "purpose": AB_PURPOSE}

    def commit_ab(self, body: dict) -> tuple[int, dict]:
        got = self._take("ab", body.get("prepare_id"), body.get("nonce"), body.get("signature"))
        if got is None:
            return 409, error("That A/B was not prepared, or was already used.", "unknown ab")
        ab_id = secrets.token_hex(8)
        with self._lock:
            _rid, state = self._promotion_of(got["repo"])
            versions = {v["id"]: v for v in state["versions"]}
            a, b = versions[got["a"]], versions[got["b"]]
            items = 20 if got["split"] == "dev" else 12
            state.setdefault("ab_results", []).insert(0, {
                "ab_id": ab_id, "a_number": a["number"], "b_number": b["number"], "split": got["split"],
                "items": items, "spent_usd": round(0.008 * items, 4), "looks": 2, "verdict": "within_noise",
                "words": f"Version {b['number']} is within the noise of version {a['number']} (+0.010; the bar was "
                         "0.040)"})
        return 200, {"ok": True, "repo": got["repo"], "ab_id": ab_id, "status": "running"}

    def stop_ab(self, body: dict) -> tuple[int, dict]:
        return 409, error("No A/B comparison is running on this repository.", "no ab")

    # --- 5.2 U1: the lineage read route (the realistic history of the calendar repo; the others' are empty) -------------
    def lineage(self, body: dict) -> tuple[int, dict]:
        """POST {repo, privacy}: the collector's lineage answer shape (loop_wiring.lineage). The calendar repo's versions
        follow the going-live state, so a go-live or a put-back in the demo moves the tree as it would there."""
        if not isinstance(body, dict) or set(body) - {"repo", "privacy"} or not isinstance(body.get("repo"), str):
            return 400, error("The request was not understood.", "invalid request")
        repo = body["repo"]
        if repo not in REPOS:
            return 404, error("No such loop repository.", "unknown repo")
        with self._lock:
            rid, state = self._promotion_of(repo)
            if state is None:
                return 200, empty_lineage(repo)
            detail = self.loops[rid]["detail"]
            started = detail["started_at"] + self._clock() - self._reference.get(rid, self.loops[rid]["now"])
            return 200, demo_lineage(state, detail, round(started, 3))


PROMOTE_PURPOSES = {"go_live": "mc-golive-v1", "revert": "mc-revert-v1", "shadow": "mc-shadow-v1"}
AB_PURPOSE = "mc-ab-v1"  # 5.2 D5
AB_SPLIT_WORDS = {"dev": "check", "holdout": "unseen"}


def ab_view(state: dict, run_started: float | None = None) -> dict:
    """5.2 D5: the collector's A/B view shape (loop_wiring.ab_view), from the demo's state. 5.2 LXd: each option also
    carries what the collector's ab_options adds since LX: the run its number comes from (1 = the oldest), that run's
    start, the version's best check score in it and the fixed outcome word (the collector's own ab_outcome, so a go-live
    or a revert in the demo moves the words as it would there). Newest run first, then newest version first, like the
    collector's newest-first record. `run_started` is the fixture run's start (moved like the feed's times); the
    earlier run started EARLIER_RUN_AGE_S before it."""
    from core.agents.loop_wiring import ab_outcome
    starts = {} if run_started is None else {2: run_started, 1: run_started - EARLIER_RUN_AGE_S}
    options = []
    for v in sorted(state["versions"], key=lambda v: (v["run"], v["number"]), reverse=True):
        appearances = [{"status": "crashed"}] if v.get("crashed") else []
        options.append({"id": v["id"], "number": v["number"], "state": v["state"], "run": v["run"],
                        "run_started": starts.get(v["run"]), "check": v["check"],
                        "outcome": ab_outcome({"state": v["state"], "was_active": v["was_active"],
                                               "appearances": appearances})})
    return {"options": options, "splits": ["dev", "holdout"], "cost_cap_usd": 2.0, "running": None,
            "recorded_running": None, "results": list(state.get("ab_results", []))[:20]}


def ab_summary(a: dict, b: dict, split: str, active: dict | None) -> str:
    """A shortened stand-in for the collector's A/B summary: its four fixed lines first."""
    words = AB_SPLIT_WORDS[split]
    return "\n".join([f"Target: {b['id']}", f"Active commit: {'none' if active is None else active['commit']}",
                      f"Against: {a['id']}", f"Split: {words} items",
                      f"A/B: version {b['number']} against version {a['number']} (needs Windows Hello)",
                      f"Items: the same {20 if split == 'dev' else 12} {words} days for both, each version scored "
                      "once; every scoring counts as a look", "Cost cap: $2.00", "Repository: mc-loop-calendar"])


# 5.2 LXd: the repo's earlier run in the A/B pickers (a stand-in id, only ever hashed into commits; never served), its
# start before the fixture run's, and its versions: (number, lineage state, best check score, crashed). The numbers
# overlap the fixture run's (2), as two real runs' do.
EARLIER_RUN = "demo-earlier-run"
EARLIER_RUN_AGE_S = 4 * 86_400
# 5.2 LX3: version 4 passed the check score (0.66 against its parent's 0.63) and the noise floor rejected it, as the
# earlier run's activity lines (EARLIER_FEED) tell
EARLIER_VERSIONS = ((4, "rejected", 0.66, False), (3, "rejected", None, True), (2, "candidate", 0.63, False))

# 5.2 LX3 (CLAUDE.md §3, tidy and untidy data): the approved fixture run's activity list is shaped like real use. The
# runner's own run (its setup, an approval made while the next try ran, a check-score rejection, a noise rejection,
# then 3 tries done) comes after the earlier run's lines: that run's setup with a free check, a setup crash and a re-run
# after a restart; a card sent and never decided, a crash and a noise rejection against version 1 while the try built on
# version 2; then the cost cap reached. Two runs, version numbers that overlap, 46 lines. Shape only: the runner's
# fixed sentences and detail keys, synthetic numbers and ids. Each line: (seconds after the earlier run's start, text,
# details). The served feed is newest first, so these go after the fixture run's lines (realistic_detail).
EARLIER_FEED_RUN_ID = "0d1e2f30-4a5b-4c6d-8e7f-000000000c0e"  # a synthetic run id (the feed's Started line carries one)
EARLIER_CARD = f"{EARLIER_FEED_RUN_ID}:card1"


def _earlier_feed_lines() -> list[tuple[float, str, dict]]:
    c = {n: demo_commit(EARLIER_RUN, n) for n in (2, 3, 4)}
    return [
        (0, "Started: improving version 1 for up to 5 tries; cost cap $3.00", {"run_id": EARLIER_FEED_RUN_ID}),
        (40, "Free check 1 of 1 scored 0.550 on check days (no AI, no cost)", {"check": 1}),
        (70, "Scored version 1 on practice days: 0.600", {"version": 1}),
        (130, "Setting up crashed: the grader stopped with an error", {"key": "w3.setup.dev", "split": "check"}),
        (140, "Running a check again: it was lost in a restart", {"key": "w4.setup.dev"}),
        (200, "Measured the noise: version 1 scored 3 times on check days (average 0.600)", {"version": 1}),
        (250, "Scored version 1 on unseen days: 0.610", {"version": 1}),
        (250, "Try 1 of 5: building on version 1", {"iteration": 1}),
        (400, "Proposed version 2", {"version": 2, "commit": c[2], "parent": 1}),
        (470, "Version 2 scored 0.650 on practice days", {"version": 2, "split": "practice"}),
        (530, "Version 2 scored 0.630 on check days", {"version": 2, "split": "check"}),
        (580, "Version 2 scored 0.660 on unseen days: better than version 1, beyond the noise",
         {"version": 2, "split": "unseen"}),
        (580, "Version 2 beat version 1 on 12 unseen days by more than the noise (+0.050; the bar was 0.037): waiting "
              "for your OK", {"version": 2, "card": EARLIER_CARD}),
        (580, "Try 2 of 5: building on version 2, waiting for your OK", {"iteration": 2}),
        (730, "Proposed version 3", {"version": 3, "commit": c[3], "parent": 2}),
        (800, "Version 3 crashed: the grader stopped with an error", {"version": 3, "key": "w9.i2.c1.dev"}),
        (800, "Try 3 of 5: building on version 2, waiting for your OK", {"iteration": 3}),
        (950, "Proposed version 4", {"version": 4, "commit": c[4], "parent": 2}),
        (1020, "Version 4 scored 0.640 on practice days", {"version": 4, "split": "practice"}),
        (1080, "Version 4 scored 0.660 on check days", {"version": 4, "split": "check"}),
        (1130, "Version 4 scored 0.640 on unseen days: within the noise of version 1",
         {"version": 4, "split": "unseen"}),
        # higher on the unseen days (+0.030) but inside the bar: the runner's within-noise words and code
        (1130, "Version 4 rejected by the rules: only +0.030, within the noise (0.037)",
         {"version": 4, "gate": "noise_floor", "reason": "within_noise", "commit": c[4]}),
        (1130, "Stopped: the next step would pass the cost cap ($2.70 spent of $3.00)",
         {"reason": "cost_cap", "estimate": 0.6}),
    ]


def earlier_feed(run_started: float) -> list[dict]:
    """The earlier run's activity lines, newest first like a served feed, its start EARLIER_RUN_AGE_S before the fixture
    run's `run_started`."""
    start = run_started - EARLIER_RUN_AGE_S
    return [{"at": round(start + s, 3), "text": text, "details": dict(details)}
            for s, text, details in reversed(_earlier_feed_lines())]


def realistic_detail(detail: dict) -> dict:
    """The fixture run's detail with the earlier run's lines after its own (older, so later in a newest-first feed)."""
    out = copy.deepcopy(detail)
    out["feed"] = [*out["feed"], *earlier_feed(out["started_at"])]
    return out


REALISTIC = ROOT / "frontend" / "src" / "loops" / "__fixtures__" / "realistic.json"


def realistic_file(fixtures: dict) -> dict:
    """What frontend/src/loops/__fixtures__/realistic.json holds (the Vitest copy of the earlier run's lines, made from
    the approved fixture run's start; `python tools/demo_loops.py --write-realistic` writes it, a test checks it)."""
    entry = next(e for e in fixtures["loops"].values() if e.get("key") == "approved")
    return {"format": 1, "generated_by": "tools/demo_loops.py --write-realistic", "key": "approved",
            "earlier_feed": earlier_feed(entry["detail"]["started_at"])}


def _check(value) -> float | None:
    """A chart point's check score as the collector's ab_options rounds it (None when not scored)."""
    return None if value is None else round(float(value), 6)


# 5.2 UV (CLAUDE.md §3, tidy and untidy data): the trust demo's extras, shaped like real use: twelve declared slices
# (synthetic snake_case names), weakness groups for each version scored on the check items whose weak count moves
# between versions (0, then 1, then 2 of 12), versions that cost differently per run (one with no check score, as an
# unscored try has), and looks past the warning point. Shape only: made-up names, scores and costs.
TRUST_SLICES = ("mondays", "tuesdays", "wednesdays", "thursdays", "fridays", "weekends", "early_starts", "late_ends",
                "long_meetings", "short_meetings", "recurring", "one_offs")
TRUST_WEAK = {1: (), 2: (7,), 4: (7, 9)}  # version -> its weak slices (1-based); 3 was not scored on the slices
TRUST_COSTS = {1: 0.08, 2: 0.086, 3: 0.112, 4: 0.124}
TRUST_SLICE_MARGIN = 0.05


def trust_extras(detail: dict) -> dict:
    """The fields show_trust lays over the realistic run's detail: slices, weakness, tradeoff and hygiene."""
    from core.agents import loop_gates
    checks = {p["version"]: p.get("check") for p in detail["chart"]["points"]}
    weakness = []
    for version, weak in TRUST_WEAK.items():
        base = checks.get(version) or 0.6
        scores = {i: round(base - (0.09 + 0.01 * i if i in weak else -0.02 + 0.004 * ((i * 7) % 11)), 3)
                  for i in range(1, len(TRUST_SLICES) + 1)}
        # the collector's own rule (loop_gates.weakness): against the version's own slice average, weak past the margin
        found = loop_gates.weakness({n: scores[i] for i, n in enumerate(TRUST_SLICES, 1)}, names=TRUST_SLICES,
                                    margin=TRUST_SLICE_MARGIN, direction="max")
        weakness.append({"version": version, **found})
    tradeoff = copy.deepcopy(detail.get("tradeoff") or {"points": [], "share": 0.2, "sigmas": 3.0})
    for point in tradeoff["points"]:
        point["cost_per_run"] = TRUST_COSTS.get(point["version"], point["cost_per_run"])
        if point["version"] == 3:
            point["check"] = None  # a try scored on the practice items only
    unseen = 12
    return {"slices": {"names": list(TRUST_SLICES), "count": len(TRUST_SLICES), "margin": TRUST_SLICE_MARGIN,
                       "min_items": 5},
            "slices_ignored": 2, "weakness": weakness, "tradeoff": tradeoff,
            "hygiene": {"state": "warn", "looks": 7, "unseen": unseen, "warn_at": 6, "fresh_at": 12,
                        "overridden": False,
                        "line": "7 looks at 12 unseen days: results are starting to fit these days",
                        "readable": True, "segment": None, "segments": []}}


def trust_ab_results() -> list[dict]:
    """Two finished A/B answers, newest first, in the collector's words (loop_gates' better / within the noise)."""
    return [{"ab_id": "a1b2c3d4e5f60718", "a_number": 2, "b_number": 4, "split": "dev", "items": 20, "spent_usd": 0.16,
             "looks": 2, "verdict": "within_noise",
             "words": "Version 4 is within the noise of version 2 (+0.010; the bar was 0.040)"},
            {"ab_id": "0f1e2d3c4b5a6978", "a_number": 1, "b_number": 2, "split": "holdout", "items": 12,
             "spent_usd": 0.1, "looks": 2, "verdict": "better",
             "words": "Version 2 is better than version 1 (+0.060; the bar was 0.040)"}]


def demo_commit(run_id: str, number: int) -> str:
    return hashlib.sha1(f"demo:{run_id}:{number}".encode()).hexdigest()


def demo_promotion(entry: dict) -> dict:
    """The approved fixture run as 5.2 D3 has it: its approved version waits to go live; version 1 is the live one."""
    detail = entry["detail"]
    run_id, approved = detail["run_id"], detail["story"]["active"]["version"]
    checks = {p["version"]: p.get("check") for p in detail["chart"]["points"]}
    # 5.2 LXd: the fixture run is run 2 of the repo's record; run 1 is an earlier run whose numbers overlap (A/B only:
    # none of its versions is approved or was active, so going live and putting back never offer them)
    versions = [{"number": n, "commit": demo_commit(run_id, n), "state": s, "was_active": n == 1, "run": 2,
                 "check": _check(checks.get(n)), "crashed": False}
                for n, s in ((1, "active"), (approved, "approved"))]
    versions += [{"number": n, "commit": demo_commit(EARLIER_RUN, n), "state": s, "was_active": False, "run": 1,
                  "check": c, "crashed": crashed} for n, s, c, crashed in EARLIER_VERSIONS]
    for v in versions:
        v["id"] = f"{v['commit']}:{hashlib.sha256(v['commit'].encode()).hexdigest()}"
    return {"repo": REPO_CAL, "versions": versions, "shadow": None, "result": {}, "batch": 0, "noun": "days"}


# 5.2 U1 (CLAUDE.md §3, tidy and untidy data): the calendar repo's lineage, shaped like real use. Three runs: this
# fixture run (run 2 of the record, as the A/B pickers number it) and the earlier run (run 1), which share their start
# version (one entry, two appearances) and whose numbers overlap (2 to 4 in both); and a run migrated from before D1
# whose times were never recorded (so the collector's rule numbers it run 3), numbered from 1 again, with long turn-down
# streaks, crashes, versions still trying when their run stopped and fields "not recorded". Its last approved version is
# the start version's parent, so the live line runs through it. Six old versions were archived past the store's cap.
# Shape only: synthetic ids, the collector's fixed labels and made-up scores. The fixture run's and the earlier run's
# states come from the going-live state (`state`), so the tree follows a go-live or a put-back.
MIGRATED_RUN_ID = "0d1e2f30-4a5b-4c6d-8e7f-0000000000a1"
MIGRATED_RUN = "demo-migrated-run"  # hashed into its commits only
MIGRATED_COUNT = 34
MIGRATED_LINE = (1, 6, 13, 21, 28)  # approved in turn (each later replaced), the live line's older part
MIGRATED_STOPPED = (33, 34)  # still being tried when that run stopped
MIGRATED_CRASHED = (9, 17, 24)
MIGRATED_ARCHIVED = 6
DEMO_PIN_HASH = "5" * 64
# the runner's version status for a lineage state (the reverse of lineage.STATE_OF, for the fixture-run versions)
STATUS_OF = {"active": "approved", "approved": "approved", "retired": "approved", "candidate": "candidate",
             "rejected": "turned_down", "shadow": "approved"}


def _appearance(run_id: str, number: int, status: str, scores, at, parent_id) -> dict:
    """One appearance with every field the collector's record has (lineage.APPEARANCE)."""
    return {"run_id": run_id, "number": number, "iteration": lineage_nr() if at == lineage_nr() else number - 1,
            "status": status, "parent_id": parent_id, "scores": scores, "judgement": None,
            "gates": [] if status != "start" else lineage_nr(), "cost_usd": 0.0 if status == "start" else 0.12,
            "unseen_looks": None, "seeds": {"eval": lineage_nr(), "start_id": lineage_nr(), "writer": "no_seed"},
            "loop_version_id": None, "pin_hash": DEMO_PIN_HASH, "loop_sha": None, "proposed_at": at,
            "decided_at": None, "sim": None}


def lineage_nr() -> str:
    from core.agents import lineage
    return lineage.NOT_RECORDED


def _scores(practice, check, unseen) -> dict:
    return {"train": practice, "dev": check, "holdout": unseen}


def _entry(vid: str, commit: str, parent_id, state: str, decision, was_active, edit, appearances: list,
           source: str = "run") -> dict:
    """One entry with every field the collector's record has (lineage.ENTRY)."""
    return {"id": vid, "commit": commit, "tree_hash": vid.split(":")[1], "rules_id": None, "made_from": parent_id,
            "parent_id": parent_id, "source": source, "state": state, "decision": decision, "was_active": was_active,
            "edit": edit, "first_seen": None, "kind": None, "appearances": appearances}


def _migrated_entries() -> list[dict]:
    nr = lineage_nr()
    ids = {}
    for n in range(1, MIGRATED_COUNT + 1):
        commit = demo_commit(MIGRATED_RUN, n)
        ids[n] = f"{commit}:{hashlib.sha256(commit.encode()).hexdigest()}"
    out = []
    for n in range(1, MIGRATED_COUNT + 1):
        line_at = max([m for m in MIGRATED_LINE if m < n], default=None)  # it was built on the newest line version
        parent = None if n == 1 else ids[line_at]
        if n in MIGRATED_LINE:
            state, decision, status = "retired", None if n == 1 else "user", "start" if n == 1 else "approved"
        elif n in MIGRATED_STOPPED:
            state, decision, status = "candidate", "stopped", "candidate"
        else:
            state, status = "rejected", "crashed" if n in MIGRATED_CRASHED else "turned_down"
            decision = "superseded" if n % 7 == 0 else "user" if n % 5 == 0 else "gate"
        check = None if status == "crashed" else round(0.40 + 0.006 * n + (0.01 if n in MIGRATED_LINE else 0), 3)
        scores = nr if n % 11 == 4 else _scores(None if check is None else round(check + 0.02, 3), check, None)
        edit = None if n == 1 else nr if n % 4 == 2 else {"files": 1 + n % 3, "added": 2 + n % 9, "removed": n % 4}
        appearances = [_appearance(MIGRATED_RUN_ID, n, status, scores, nr, nr if n % 6 == 3 else parent)]
        out.append(_entry(ids[n], ids[n].split(":")[0], nr if n == 2 else parent, state, decision, nr, edit,
                          appearances, source="migrated_run"))
    return out


def demo_lineage(state: dict, detail: dict, run_started: float) -> dict:
    """The calendar repo's lineage answer (loop_wiring.lineage's shape; entries through the collector's own
    lineage.entry_view), newest first. `run_started`: the fixture run's start, moved like the feed's times."""
    from core.agents import lineage
    migrated = _migrated_entries()
    points = {p["version"]: p for p in detail["chart"]["points"]}
    versions = {(v["run"], v["number"]): v for v in state["versions"]}
    earlier_start = run_started - EARLIER_RUN_AGE_S
    fixture_id, earlier_id = detail["run_id"], EARLIER_FEED_RUN_ID
    start = versions[(2, 1)]
    start_appearances = [
        _appearance(earlier_id, 1, "start", _scores(0.6, 0.6, 0.61), round(earlier_start, 3), None),
        _appearance(fixture_id, 1, "start", _scores(points[1]["practice"], points[1]["check"], points[1]["unseen"]),
                    round(run_started, 3), None),
    ]
    line_top = migrated[MIGRATED_LINE[-1] - 1]["id"]
    entries = list(migrated)
    entries.append(_entry(start["id"], start["commit"], line_top, start["state"],
                          "user" if start["was_active"] else None, start["was_active"],
                          {"files": 2, "added": 14, "removed": 5}, start_appearances))
    earlier = {2: (400, 1, _scores(0.65, 0.63, 0.66), "candidate"), 3: (730, 2, None, "crashed"),
               4: (950, 2, _scores(0.64, 0.66, 0.64), "turned_down")}
    for n, (offset, parent_n, scores, status) in earlier.items():
        v, parent = versions[(1, n)], versions[(1, parent_n)] if parent_n != 1 else start
        decision = "stopped" if v["state"] == "candidate" else "gate"
        entries.append(_entry(v["id"], v["commit"], parent["id"], v["state"], decision, v["was_active"],
                              {"files": 1, "added": 4 + n, "removed": n - 1},
                              [_appearance(earlier_id, n, status, scores or _scores(None, None, None),
                                           round(earlier_start + offset, 3), parent["id"])]))
    fixture_versions = [(n, p) for n, p in sorted(points.items()) if n != 1]
    for n, p in fixture_versions:
        v = versions.get((2, n))
        commit = v["commit"] if v is not None else demo_commit(fixture_id, n)
        vid = v["id"] if v is not None else f"{commit}:{hashlib.sha256(commit.encode()).hexdigest()}"
        parent = start["id"] if p["parent"] == 1 else versions[(2, p["parent"])]["id"]
        st = v["state"] if v is not None else "rejected"
        decision = "user" if st in ("approved", "active", "retired") else "gate"
        status = STATUS_OF[st] if v is not None else "turned_down"
        entries.append(_entry(vid, commit, parent, st, decision, v["was_active"] if v is not None else False,
                              {"files": 1, "added": 6 + n, "removed": 2},
                              [_appearance(fixture_id, n, status, _scores(p["practice"], p["check"], p["unseen"]),
                                           round(run_started + 600 * (n - 1), 3), parent)]))
    active = next((e["id"] for e in entries if e["state"] == "active"), None)
    views = [lineage.entry_view(e) for e in reversed(entries)]  # newest first, as the collector serves them
    return {"ok": True, "format": lineage.FORMAT, "repo": state["repo"], "readable": True, "history_incomplete": False,
            "entries": views, "same_rules": [], "active": active, "next_number": max(MIGRATED_COUNT, 4) + 1,
            "archives": [{"archive": 1, "count": MIGRATED_ARCHIVED}], "archived_count": MIGRATED_ARCHIVED,
            "total_entries": len(views), "truncated": 0}


def empty_lineage(repo: str) -> dict:
    """A known repo with no history yet (loop_wiring.lineage when the store does not exist)."""
    from core.agents import lineage
    return {"ok": True, "format": lineage.FORMAT, "repo": repo, "readable": True, "history_incomplete": False,
            "entries": [], "same_rules": [], "active": None, "next_number": None, "archives": [], "archived_count": 0,
            "total_entries": 0, "truncated": 0}


def promotion_view(state: dict) -> dict:
    """The collector's promotion_view shape (loop_wiring.promotion_view), from the demo's state."""
    active = next((v for v in state["versions"] if v["state"] == "active"), None)
    ref = None if active is None else {"id": active["id"], "number": active["number"], "commit": active["commit"]}
    candidates = []
    for v in state["versions"]:
        if v["state"] != "approved":
            continue
        result = state["result"].get(v["id"])
        if result is not None:
            question, recommend = (f"Version {v['number']} was no worse than version {ref['number']} on "
                                   f"{result['items']} new days (at worst {result['lower']:+.2f}; allowed -0.03). "
                                   "Make it live?"), "go_live"
        else:
            question, recommend = (f"Shadow first (recommended): version {v['number']} against version "
                                   f"{ref['number']} on 40 new days. Or make version {v['number']} live now?"), "shadow"
        candidates.append({"id": v["id"], "number": v["number"], "commit": v["commit"], "state": "approved",
                           "question": question, "recommend": recommend, "shadow_possible": state["batch"] < 3,
                           "no_shadow": None if state["batch"] < 3 else "fresh_items_used", "result": result})
    reverts = [{"id": v["id"], "number": v["number"], "commit": v["commit"]} for v in state["versions"]
               if v["state"] == "retired" and v["was_active"]]
    # 5.2 UV: a running shadow (only the trust demo starts one: the demo's own shadow ends at once) blocks the rest
    shadow = state.get("shadow")
    return {"repo": state["repo"], "readable": True, "active": ref, "ref": "ok",
            "blocked": None if shadow is None else "shadow_running", "shadow": copy.deepcopy(shadow),
            "candidates": candidates, "reverts": reverts}


def promotion_summary(action: str, version: dict, active: dict | None, state: dict) -> str:
    """A shortened stand-in for the collector's promotion summary: the two fixed lines first, then the move."""
    now = "none" if active is None else active["commit"]
    head = [f"Target: {version['id']}", f"Active commit: {now}"]
    n, a = version["number"], "no version" if active is None else f"version {active['number']}"
    body = {
        "go_live": [f"Make version {n} live (needs Windows Hello)",
                    f"After this: version {n} is the active version and new loop runs start from it; {a} is kept and "
                    "can be put back"],
        "revert": [f"Put back version {n} (needs Windows Hello)", f"After this: version {n} is the active version again"],
        "shadow": [f"Shadow version {n} against {a} (needs Windows Hello)",
                   f"Test, declared now: version {n} passes if it is no worse than {a} by more than 0.030 on the "
                   "loop's score (one-sided 95 %)",
                   f"Fresh items: 40 new days, batch {state['batch'] + 1}", "Cost cap: $2.00 (estimate about $0.32)"],
    }[action]
    return "\n".join([*head, *body, "Repository: mc-loop-calendar"])


def card_summary(detail: dict, card: dict, decision: str) -> str:
    """What Windows Hello is asked to approve for a card decision: the shape C6 asks C5b to sign (planner review M-b).
    It names the loop (goal and short run id), the version and the decision, and carries the numbers the card showed, so
    the signed text alone says what was decided and why. The grader pin is in full: it is signed text, the one place a
    raw commit is shown outside a details fold (the setup summary does the same)."""
    version, against = card["version"], card["against"]
    labels, loop = detail["labels"], detail["loop"]
    change = (f"Change: make version {version} the active version of the loop (it replaces version {against})"
              if decision == "approve" else f"Change: turn down version {version}; version {against} stays active")
    return "\n".join([
        change,
        f"Decision: {'approve' if decision == 'approve' else 'turn down'} version {version}",
        f"Loop: {loop['goal']} (run {detail['run_id'][:8]})",
        f"Repository: {detail['meta']['repo']}",
        f"Evidence: {card['improvement']:+.3f} against version {against} on {card['unseen_items']} {labels['unseen']}; "
        f"it needed more than ±{card['bar']:.3f} to count",
        f"Unseen looks: the {labels['unseen']} have been scored "  # C9: the collector's card_summary line
        f"{'once' if card['unseen_looks'] == 1 else str(card['unseen_looks']) + ' times'} under this grader pin",
        f"Cost to find: ${card['cost_usd']:.2f}",
        f"Grader pin: {detail['meta']['pin_commit']}",
    ])


def decide(detail: dict, row: dict | None, card: dict, approved: bool) -> None:
    """A decision on the waiting card, applied to the view model as the runner would show it, so the story card,
    the chart and the list row agree (review M7): the card goes, Needs you says nothing, the version is approved (the
    active one) or turned down, and the best-vs-baseline word is worked out again on the bar's scale."""
    version = card["version"]
    story, chart = detail["story"], detail["chart"]
    point = next((p for p in chart["points"] if p["version"] == version), None)
    detail["card"] = None
    story["pending"] = None
    story["needs"] = {"kind": "nothing", "version": None, "card_id": None}
    story["now"]["waiting_for_ok"] = False
    if point is not None:
        point["status"] = "approved" if approved else "rejected"
    if approved and point is not None:
        story["active"] = {"version": version, "practice": point["practice"], "check": point["check"],
                           "unseen": point["unseen"]}
        story["now"]["building_on"] = version
        if chart["noise_band"] is not None and point["unseen_mean"] is not None:
            chart["noise_band"] = {**chart["noise_band"], "center": point["unseen_mean"]}
    active = next((p for p in chart["points"] if p["version"] == story["active"]["version"]), None)
    base_mean, band = story["baseline"]["unseen_mean"], chart["noise_band"]
    if active is None or active["unseen_mean"] is None or base_mean is None or band is None:
        story["best_vs_baseline"] = None
    else:
        diff = active["unseen_mean"] - base_mean
        diff = diff if detail["loop"]["direction"] == "max" else -diff
        bar = band["half_width"]
        story["best_vs_baseline"] = "better" if diff > bar else "worse" if diff < -bar else "within_noise"
    if row is not None:
        row["pending_version"] = None
        row["active_version"] = story["active"]["version"]


def error(message: str, code: str) -> dict:
    return {"detail": {"message": message, "error": code}}


def add_loop_routes(app, demo: DemoLoops | None = None) -> DemoLoops:
    """Adds the signed loop routes (demo key) and the reset route to `app`, at the front of its routes."""
    from fastapi import Request
    from fastapi.responses import Response
    from core.agents import api as agents_api

    demo = demo or DemoLoops()
    auth = agents_api.AppAuth(agents_api.DEMO_KEY)
    before = len(app.router.routes)

    def plain(status: int, payload: dict) -> Response:
        return Response(json.dumps(payload).encode(), status_code=status, media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    def signed(header: str, status: int, payload: dict) -> Response:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        return Response(body, status_code=status, media_type="application/json",
                        headers={PROOF_HEADER: auth.proof(header, status, body), "Cache-Control": "no-store"})

    def raw_target(request: Request) -> str:
        raw = request.scope.get("raw_path") or request.scope["path"].encode()
        query = request.scope.get("query_string") or b""
        return raw.decode("latin-1") + ("?" + query.decode("latin-1") if query else "")

    async def check(request: Request) -> tuple[str | None, bytes, Response | None]:
        values = request.headers.getlist(AUTH_HEADER)
        body = await request.body()
        if len(body) > MAX_BODY or len(values) != 1 or not auth.verify(values[0], request.method, raw_target(request), body):
            return None, b"", plain(401, error("unauthorized", "unauthorized"))
        return values[0], body, None

    def json_body(raw: bytes) -> dict | None:
        try:
            got = json.loads(raw or b"null")
        except ValueError:
            return None
        return got if isinstance(got, dict) else None

    async def loops_list(request: Request):
        header, _, refusal = await check(request)
        return refusal or signed(header, 200, demo.list())

    async def loop_detail(request: Request, run_id: uuid.UUID):
        header, _, refusal = await check(request)
        if refusal is not None:
            return refusal
        got = demo.detail(str(run_id))
        return signed(header, 200, got) if got is not None else signed(header, 404, error("No such loop.", "unknown loop"))

    def post(action):
        async def route(request: Request):
            header, raw, refusal = await check(request)
            if refusal is not None:
                return refusal
            body = json_body(raw)
            if body is None:
                return signed(header, 400, error("invalid request", "invalid body"))
            status, payload = action(body)
            return signed(header, status, payload)
        return route

    app.add_api_route(PREFIX, loops_list, methods=["GET"], include_in_schema=False)
    for name, action in (("options", lambda body: (200, demo.options())), ("pin", demo.pin),
                         ("prepare", demo.prepare_launch), ("commit", demo.commit_launch),
                         ("card/prepare", demo.prepare_card), ("card/commit", demo.commit_card), ("stop", demo.stop),
                         ("promote/prepare", demo.prepare_promotion), ("promote/commit", demo.commit_promotion),
                         ("shadow/stop", demo.stop_shadow), ("next-action", demo.next_action),
                         ("ab/prepare", demo.prepare_ab), ("ab/commit", demo.commit_ab), ("ab/stop", demo.stop_ab),
                         ("lineage", demo.lineage)):  # 5.2 U1
        app.add_api_route(f"{PREFIX}/{name}", post(action), methods=["POST"], include_in_schema=False)
    # a run id is a uuid: the route matches only that shape, so it never shadows a fixed path added later (review L-h)
    app.add_api_route(PREFIX + "/{run_id:uuid}", loop_detail, methods=["GET"], include_in_schema=False)

    def demo_loops_reset():
        demo.reset()
        return {"ok": True}

    app.add_api_route("/api/demo/loops/reset", demo_loops_reset, methods=["POST"], include_in_schema=False)

    def demo_loops_detail_only():
        return {"ok": True, "added": demo.show_detail_only()}

    app.add_api_route("/api/demo/loops/detail-only", demo_loops_detail_only, methods=["POST"], include_in_schema=False)

    def demo_loops_trust():
        return {"ok": demo.show_trust()}

    app.add_api_route("/api/demo/loops/trust", demo_loops_trust, methods=["POST"], include_in_schema=False)

    def demo_loops_state_unreadable():  # 5.3 FX1
        demo.show_state_unreadable()
        return {"ok": True}

    app.add_api_route("/api/demo/loops/state-unreadable", demo_loops_state_unreadable, methods=["POST"],
                      include_in_schema=False)
    # first match wins in Starlette: move these routes ahead of any (later or earlier) real loop route on the same path
    added = app.router.routes[before:]
    del app.router.routes[before:]
    app.router.routes[0:0] = added
    return demo


LINEAGE_FIXTURE = ROOT / "frontend" / "src" / "loops" / "__fixtures__" / "lineage.json"


def lineage_file(fixtures: dict) -> dict:
    """5.2 U1: what frontend/src/loops/__fixtures__/lineage.json holds: the demo's calendar lineage after version 2 went
    live (so its line holds a superseded live version, as after the D3 spec's go-live), at the fixture's own times
    (`--write-lineage` writes it, a test checks it is current). The Vitest realistic tests read it."""
    entry = next(e for e in fixtures["loops"].values() if e.get("key") == "approved")
    state = demo_promotion(entry)
    approved = next(v for v in state["versions"] if v["state"] == "approved")
    for v in state["versions"]:
        if v["state"] == "active":
            v["state"] = "retired"
    approved["state"], approved["was_active"] = "active", True
    answer = demo_lineage(state, entry["detail"], entry["detail"]["started_at"])
    return {"format": 1, "generated_by": "tools/demo_loops.py --write-lineage", "key": "approved",
            "lineage": answer}


def render_lineage(fixtures: dict | None = None) -> str:
    """lineage.json's exact text: 2-space JSON with each list of numbers on one line (`"numbers": [1, 4]`), the shape
    prettier keeps, so the frontend's format check passes on the generated file."""
    import re
    text = json.dumps(lineage_file(fixtures if fixtures is not None else load_fixtures()), indent=2)
    return re.sub(r"\[\n\s*(-?[\d.]+(?:,\n\s*-?[\d.]+)*)\n\s*\]",
                  lambda m: "[" + ", ".join(x.strip() for x in m.group(1).split(",")) + "]", text) + "\n"


def render_realistic(fixtures: dict | None = None) -> str:
    """realistic.json's exact text: 2-space JSON, the shape prettier keeps (the frontend's format check reads it)."""
    return json.dumps(realistic_file(fixtures if fixtures is not None else load_fixtures()), indent=2) + "\n"


def main(argv=None) -> int:
    """`--write-realistic` writes frontend/src/loops/__fixtures__/realistic.json; `--check-realistic` says if it drifted."""
    argv = sys.argv[1:] if argv is None else argv
    if argv in (["--write-lineage"], ["--check-lineage"]):  # 5.2 U1
        text = render_lineage()
        if argv == ["--write-lineage"]:
            LINEAGE_FIXTURE.write_bytes(text.encode("utf-8"))
            return 0
        current = LINEAGE_FIXTURE.read_text(encoding="utf-8") if LINEAGE_FIXTURE.exists() else ""
        print("lineage.json is up to date" if current == text else
              "frontend/src/loops/__fixtures__/lineage.json is out of date: run tools/demo_loops.py --write-lineage")
        return 0 if current == text else 1
    text = render_realistic()
    if argv == ["--check-realistic"]:
        current = REALISTIC.read_text(encoding="utf-8") if REALISTIC.exists() else ""
        print("realistic.json is up to date" if current == text else
              "frontend/src/loops/__fixtures__/realistic.json is out of date: run tools/demo_loops.py --write-realistic")
        return 0 if current == text else 1
    if argv != ["--write-realistic"]:
        print("usage: demo_loops.py --write-realistic | --check-realistic | --write-lineage | --check-lineage")
        return 2
    REALISTIC.write_bytes(text.encode("utf-8"))  # LF endings (frontend files are LF)
    return 0


if __name__ == "__main__":
    sys.exit(main())
