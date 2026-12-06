r"""Stage 5.1 C6: the loop UI's fixtures, made by the REAL loop runner (core/agents/loop_runner.py) driven with C5a's test
fakes (tests/loop_runner_fakes.py), so the fixtures can't drift from the view model C6 builds against.

Run (from the repo root, with the project's interpreter):

    .venv\Scripts\python.exe tools\gen_loop_fixtures.py          write frontend/src/loops/__fixtures__/loops.json
    .venv\Scripts\python.exe tools\gen_loop_fixtures.py --check  exit 1 when the committed file is out of date

The file holds, per loop run, what C5b's routes are to serve (docs/briefs/s5-c5b-runner-wiring.md item 10):
`detail` is `GET /api/agents/loops/{run_id}` (C5a's view model verbatim plus `ref_mirror`), and `list` is the list
route's rows, each made from its view model by `list_item` (the mapping C6 asks C5b to serve). Both the Vitest tests and
the demo server (tools/demo_loops.py) read this one file. Times are the runner's own clock (seconds); the demo server
moves them so the newest feed line is a few minutes old, and the tests pass the fixture's `now` as the clock.

Runs at different stages (5.2 D4 adds an arithmetic loop with free checks, advice and the rough band): setup running, mid-loop with turn-downs and a crash, a crash streak stopped, a pending
card from best of 3, a superseded card, and a stopped loop with an approved promotion (calendar-style loops count
"days", pipeline-style ones "tasks").
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # run as `python tools\gen_loop_fixtures.py`: the repo root is not on the path yet
    sys.path.insert(0, str(ROOT))

from core.agents import lineage as lg  # noqa: E402
from core.agents import loop_runner as lr  # noqa: E402
from core.agents.loops import EvalFile, EvalRun, ItemResult  # noqa: E402
from tests.loop_runner_fakes import Sim, facts  # noqa: E402

OUT = ROOT / "frontend" / "src" / "loops" / "__fixtures__" / "loops.json"
T0 = 1_763_800_000.0  # the runs' start (the runner's clock is seconds; any fixed value keeps the file stable)
DAY = 86_400.0
FORMAT = 1

CALENDAR = {"name": "calendar", "goal": "Schedules your day to match your calendar", "item_noun": "day",
            "primary": "match_rate", "direction": "max", "baseline": "initial",
            "splits": {"train": 40, "dev": 20, "holdout": 12}, "rung": "5B", "budgets": {"cost_cap_usd": 8.0},
            "models": {"proposer": "sonnet", "eval": "haiku"}, "runs_candidate_code": False}
PIPELINE = {"name": "pipeline", "goal": "Writes small dashboard steps that pass their hidden tests", "item_noun": "task",
            "primary": "pass_rate", "direction": "max", "baseline": "initial",
            "splits": {"train": 16, "dev": 8, "holdout": 8}, "rung": "5B", "budgets": {"cost_cap_usd": 25.0},
            "models": {"proposer": "sonnet", "eval": "haiku"}, "runs_candidate_code": True}

# 5.2 D4: a third task with two free ceiling checks (the outer loop's fixture: free checks, advice, the rough band)
ARITHMETIC = {"name": "arithmetic", "goal": "Answers small arithmetic questions correctly", "item_noun": "question",
              "primary": "accuracy", "direction": "max", "baseline": "initial",
              "splits": {"train": 10, "dev": 10, "holdout": 10}, "rung": "5A", "budgets": {"cost_cap_usd": 4.0},
              "models": {"proposer": "sonnet", "eval": "haiku"}, "runs_candidate_code": False,
              "ceiling_checks": ["add_only", "first_number"]}

MIRRORS = ("ok", "differs", "unknown")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def commit_of(run: str, i: int) -> str:
    return sha(f"commit:{run}:{i}")[:40]


def tree_of(run: str, i: int) -> str:
    return sha(f"tree:{run}:{i}")


class Loop:
    """One run driven like C5b would: the fakes' Sim plumbing, with eval files sized to this loop's own splits."""

    def __init__(self, run_id: str, doc: dict, *, t0: float = T0, **run_over):
        """`t0`: when the run started (s5-loops-list: an older ended run starts days before T0, so the list's "newest
        first" and the runs' own dates agree)."""
        self.doc = doc
        self.run_id = run_id
        start = {"number": run_over.pop("start_number", 1), "commit": commit_of(run_id, 0), "tree_hash": tree_of(run_id, 0)}
        self.sim = Sim(json.dumps(doc), run_id=run_id, start=start, started_at=t0, first_estimates=None, **run_over)
        self.sim.now = t0
        self.items = {s: [sha(f"{run_id}:{s}:{i}") for i in range(n)] for s, n in doc["splits"].items()}
        self.proposals = 0

    def wait(self, seconds: float) -> "Loop":
        self.sim.now += seconds
        return self

    def file(self, split: str, scores, *, runs: int = 1, checks=None, cost: float | None = None) -> EvalFile:
        """`scores`: one value per item (a list), or a list of such lists (one per run); passed when >= 0.5. 5.2 D5: a
        loop that declares slices gets them per run from `self.slices(split, run, mean)` (see sliced_loop)."""
        keys = self.items[split]
        rows = scores if runs > 1 else [scores]
        out = []
        for r, row in enumerate(rows):
            values = [float(v) for v in row]
            assert len(values) == len(keys), (split, len(values), len(keys))
            items = {k: ItemResult(v, v >= 0.5) for k, v in zip(keys, values)}
            mean = sum(values) / len(values)
            slices = self.slices(split, r, mean)
            counts = {n: SLICE_ITEMS for n in slices} or None  # D5 fix round: the grader's counts, required with slices
            out.append(EvalRun({self.doc["primary"]: mean}, items, dict(checks or {}), slices, counts))
        per_item = 0.004 if self.doc["models"]["eval"] == "haiku" else 0.02
        return EvalFile(split, tuple(out), round(per_item * len(keys) * runs, 4) if cost is None else cost, 1, None,
                        self.undeclared)

    slice_hurt = None  # 5.2 D5: the slice a planted try makes worse on the unseen items (sliced_loop)
    undeclared = 0  # 5.2 D5: how many undeclared slice names each eval file reported (dropped by the reader)

    def slices(self, split: str, run: int, mean: float) -> dict:
        names = self.doc.get("slices") or []
        wobble = (0.0, 0.01, -0.01)[run % 3] if split == "dev" else 0.0
        out = {n: round(min(1.0, max(0.0, mean + (i - 1) * 0.1 + wobble)), 4) for i, n in enumerate(names)}
        if self.slice_hurt is not None and split == "holdout":
            out[self.slice_hurt] = 0.1
        return out

    def spread(self, split: str, mean: float, wobble: float = 0.12, seed: int = 0) -> list[float]:
        """Per-item scores around `mean` (deterministic): a realistic, uneven item set."""
        n = len(self.items[split])
        pattern = [((i * 7 + seed * 3) % 5 - 2) / 2 for i in range(n)]  # -1 .. 1, mean 0 for n a multiple of 5
        shift = sum(pattern) / n
        return [round(min(1.0, max(0.0, mean + wobble * (p - shift))), 4) for p in pattern]

    def setup(self, practice: float, check: float, unseen: float, check_runs=(0.0, 0.01, -0.01)) -> "Loop":
        self.sim.tick()
        self.wait(70).sim.end_eval(self.file("train", self.spread("train", practice)))
        reruns = [self.spread("dev", check + d, seed=1) for d in check_runs]
        self.wait(90).sim.end_eval(self.file("dev", reruns, runs=lr.K_RERUNS))
        self.wait(60).sim.end_eval(self.file("holdout", self.spread("holdout", unseen, seed=2)))
        return self

    def free_check(self, mean: float) -> "Loop":
        """5.2 D4: one free ceiling check (no model call, no cost) on the check items."""
        made = self.file("dev", self.spread("dev", mean, seed=5), cost=0.0)
        self.wait(20).sim.end_eval(EvalFile("dev", made.runs, 0.0, 0, None))
        return self

    def propose(self, ok: bool = True, cost: float = 0.31) -> "Loop":
        self.proposals += 1
        self.wait(150).sim.end_proposer(self.proposals if ok else None, ok=ok, cost=cost)
        return self

    def gates(self, **over) -> "Loop":
        work = self.sim.work
        assert work is not None and work["op"] == "pregates", work
        self.wait(5).sim.send(facts(work["key"], tree_of(self.run_id, self.proposals), self.sim.rung, **over))
        return self

    def status(self) -> str:
        return self.sim.s["candidates"][-1]["status"]

    def score(self, practice: float, check: float, checks=None) -> "Loop":
        if self.status() == "eval_train":
            self.wait(70).sim.end_eval(self.file("train", self.spread("train", practice, seed=3), checks=checks))
        if self.status() == "eval_dev":
            self.wait(60).sim.end_eval(self.file("dev", self.spread("dev", check, seed=4), checks=checks))
        return self

    def unseen(self, mean: float) -> "Loop":
        self.wait(50).sim.end_eval(self.file("holdout", self.spread("holdout", mean, seed=2)))
        return self

    def crash_eval(self) -> "Loop":
        self.wait(40).sim.end_eval(None, outcome="error", message="exit 1")
        return self

    def decide(self, approved: bool) -> "Loop":
        card = self.sim.card()
        assert card is not None
        self.wait(300).sim.send(lr.Decision(card["id"], approved))
        return self

    def stop(self) -> "Loop":
        self.wait(30).sim.send(lr.StopRequested())
        return self

    def tick(self) -> "Loop":
        self.sim.tick()
        return self


# --- the seven runs -----------------------------------------------------------------------------------------------------------
def setting_up() -> Loop:
    """A calendar loop in its setup: practice days scored, the noise re-runs on check days in flight."""
    loop = Loop("2f1c0a9e-5b7d-4c3a-9e10-000000000c01", CALENDAR, start_number=1)
    loop.sim.tick()
    loop.wait(70).sim.end_eval(loop.file("train", loop.spread("train", 0.61)))
    loop.sim.launch()
    return loop.wait(40)


def mid_loop() -> Loop:
    """A pipeline loop at try 5: a size-budget turn-down, a crash, a failed hard check, one within the noise; now scoring."""
    loop = Loop("7a3e9d10-2c44-4f8b-8d21-000000000c02", PIPELINE, start_number=3)
    loop.setup(0.56, 0.55, 0.56)
    loop.propose().gates(line_counts={"rules.md": (1612, 80)})  # try 1: too long
    loop.propose().gates().score(0.6, 0.6)  # try 2 ...
    assert loop.status() == "holdout", loop.status()
    loop.crash_eval()  # ... crashes on its unseen tasks
    loop.propose().gates().score(0.62, 0.6, checks={"no_network_calls": False})  # try 3: a failed hard check
    loop.propose().gates().score(0.6, 0.6).unseen(0.565)  # try 4: within the noise
    loop.propose().gates()  # try 5: scoring on practice tasks now
    loop.sim.launch()
    return loop.wait(20)


def crash_streak() -> Loop:
    """A calendar loop stopped by three proposal crashes in a row (one alert)."""
    loop = Loop("c4b2a8f0-91d3-4e6a-b7c5-000000000c03", CALENDAR, start_number=1, t0=T0 - 1 * DAY)
    loop.setup(0.6, 0.6, 0.61)
    for _ in range(lr.MAX_CRASHES):
        loop.propose(ok=False, cost=0.05)
    return loop.wait(10)


def pending_best_of_3() -> Loop:
    """A calendar loop with best of 3: try 1 picked version 4, which beat the start on unseen days; waiting for the OK."""
    loop = Loop("9d0e7c21-3a5b-4f6e-8c9d-000000000c04", CALENDAR, start_number=1, best_of=3, cost_cap_usd=15.0)
    loop.setup(0.62, 0.62, 0.64)
    loop.propose().gates().score(0.66, 0.66)
    loop.propose().gates().score(0.69, 0.7)
    loop.propose().gates().score(0.65, 0.64)
    loop.unseen(0.71)  # the winner (version 3) on unseen days
    loop.sim.launch()  # try 2 builds on it tentatively: proposing now
    return loop.wait(30)


def superseded() -> Loop:
    """A pipeline loop where version 5 was carded, then version 6 (built on 5) beat the active version again."""
    loop = Loop("e8f7d6c5-b4a3-4291-8f7e-000000000c05", PIPELINE, start_number=3)
    loop.setup(0.5, 0.5, 0.5)
    loop.propose().gates().score(0.56, 0.58).unseen(0.6)  # version 4: card 1
    loop.propose().gates().score(0.6, 0.66).unseen(0.66)  # version 5: card 2 replaces card 1
    loop.tick()
    return loop.wait(15)


def repeats_3() -> Loop:
    """RG: a calendar loop with 3 runs per candidate on unseen days: version 6 beat the noise floor on only 4 changed
    days (the paired check: too few to tell), version 7 was better on every unseen day; waiting for the OK."""
    loop = Loop("5c6d7e8f-9a0b-4c1d-8e2f-000000000c07", CALENDAR, start_number=5, repeats=3, iterations=4)
    loop.sim.tick()
    loop.wait(70).sim.end_eval(loop.file("train", loop.spread("train", 0.6)))
    reruns = [loop.spread("dev", 0.6 + d, seed=1) for d in (0.0, 0.01, -0.01)]
    loop.wait(90).sim.end_eval(loop.file("dev", reruns, runs=lr.K_RERUNS))
    base = loop.spread("holdout", 0.6, seed=2)
    loop.wait(150).sim.end_eval(loop.file("holdout", [base, base, base], runs=3))
    loop.propose().gates().score(0.64, 0.64)
    four = [min(1.0, v + 0.3) if i < 4 else v for i, v in enumerate(base)]
    loop.wait(150).sim.end_eval(loop.file("holdout", [four, four, four], runs=3))  # version 6: too few changed
    assert loop.sim.s["versions"]["6"]["gate"]["gate"] == "paired", loop.sim.s["versions"]["6"]["gate"]
    loop.propose().gates().score(0.66, 0.68)
    better = [round(v + 0.08, 4) for v in base]
    loop.wait(150).sim.end_eval(loop.file("holdout", [better, [v + 0.01 for v in better], [v - 0.01 for v in better]],
                                          runs=3))  # version 7: a card
    assert loop.sim.card() is not None
    loop.sim.launch()  # try 3 builds on it tentatively: proposing now
    return loop.wait(25)


def approved_and_stopped() -> Loop:
    """A calendar loop: version 2 carded and approved by the user, two later turn-downs, stopped after 3 tries."""
    loop = Loop("41a2b3c4-d5e6-4f70-8a9b-000000000c06", CALENDAR, start_number=1, iterations=3, t0=T0 - 2 * DAY)
    loop.setup(0.6, 0.6, 0.62)
    loop.propose().gates().score(0.64, 0.65).unseen(0.68)  # version 2: card
    loop.decide(True)
    loop.propose().gates().score(0.64, 0.6)  # version 3: not better on check days than version 2
    loop.propose().gates().score(0.66, 0.7).unseen(0.685)  # version 4: within the noise
    loop.tick()
    return loop.wait(120)


def plateau_stop() -> Loop:
    """s5-loops-list: an older calendar run stopped by 3 turn-downs in a row (each new version worse on check days)."""
    loop = Loop("3b4c5d6e-7f80-4a91-b2c3-000000000c08", CALENDAR, start_number=1, plateau=3, iterations=6,
                t0=T0 - 3 * DAY)
    loop.setup(0.6, 0.6, 0.6)
    for practice, check in ((0.61, 0.56), (0.62, 0.55), (0.6, 0.57)):
        loop.propose().gates().score(practice, check)
    loop.tick()
    return loop.wait(60)


def stopped_by_you() -> Loop:
    """s5-loops-list: an older calendar run the user stopped after one try (its version within the noise)."""
    loop = Loop("6e7f8091-a2b3-4c4d-9e5f-000000000c09", CALENDAR, start_number=1, t0=T0 - 5 * DAY)
    loop.setup(0.58, 0.58, 0.6)
    loop.propose().gates().score(0.62, 0.63).unseen(0.61)
    loop.stop()
    loop.tick()
    return loop.wait(30)


def outer_loop() -> Loop:
    """5.2 D4: an arithmetic loop with two free checks, run before any paid step: the first is as good as the starting
    version on check questions (little room); the setup is done and the first try is proposing, so the noise band is
    still the rough one (no unseen judgement yet)."""
    loop = Loop("8f9a0b1c-2d3e-4f5a-9b6c-000000000c10", ARITHMETIC, start_number=1, t0=T0 - 0.5 * DAY)
    loop.sim.tick()
    loop.free_check(0.6).free_check(0.2)
    loop.wait(70).sim.end_eval(loop.file("train", loop.spread("train", 0.6)))
    reruns = [loop.spread("dev", 0.6 + d, seed=1) for d in (0.0, 0.02, -0.02)]
    loop.wait(90).sim.end_eval(loop.file("dev", reruns, runs=lr.K_RERUNS))
    loop.wait(60).sim.end_eval(loop.file("holdout", loop.spread("holdout", 0.6, seed=2)))
    loop.sim.launch()  # try 1: proposing now
    return loop.wait(30)


SLICED = {**ARITHMETIC, "name": "arithmetic-sliced", "slices": ["add", "sub", "mul"]}
SLICE_ITEMS = 20  # each declared slice's item count the sliced loop's grader reports (synthetic)
SLICED.pop("ceiling_checks")


def sliced_loop() -> Loop:
    """5.2 D5: an arithmetic loop that declares three slices (its grader reports two more, dropped and counted). Try 1 is
    better overall but makes one slice worse on the unseen questions: the slice guard turns it down. Try 2 passes every
    gate and waits on its card (weakness groups and the trade-off points per scored version)."""
    loop = Loop("8f9a0b1c-2d3e-4f5a-9b6c-000000000c11", SLICED, start_number=1, t0=T0 - 0.4 * DAY)
    loop.undeclared = 2
    loop.setup(0.5, 0.5, 0.5)
    loop.slice_hurt = "sub"
    loop.propose().gates().score(0.7, 0.7).unseen(0.8)  # try 1: better, but sub drops on the unseen questions
    assert loop.sim.s["versions"]["2"]["gate"]["gate"] == "slice_guard", loop.sim.s["versions"]["2"]["gate"]
    loop.slice_hurt = None
    loop.propose().gates().score(0.7, 0.7).unseen(0.8)  # try 2: a card
    assert loop.sim.card() is not None
    return loop.wait(30)


HYGIENE_ID = "8f9a0b1c-2d3e-4f5a-9b6c-000000000c12"
HYGIENE_PRIOR = 13  # unseen looks of earlier runs and A/Bs at the pin (D3's accounting)


def hygiene_loop() -> Loop:
    """5.2 D6: a calendar run on a pin whose 12 unseen days were already looked at 13 times by earlier runs and A/Bs. A
    re-export (DATASET below) moved 2 former unseen days to the check days after 3 of those looks; this run's own unseen
    scorings (the start version's and try 1's) bring the current version's looks to 15 - 3 = 12 of 12: "fresh set
    needed", with the "unseen items worn" advice. Try 1 waits on its card."""
    prior = {"train": 0, "dev": 0, "holdout": HYGIENE_PRIOR}
    # 5.2 FX1: this demo's pin was worn past its fresh-set number before the hard cap on unseen looks existed; the cap
    # (which would now stop this run) is lifted here so the demo stays as it was until the page knows the new stop
    # reason (a request to the planner: redo this demo then, with the run stopped by the cap)
    real_cap = lr.loop_gates.unseen_cap
    lr.loop_gates.unseen_cap = lambda n, override=None: 100
    try:
        loop = Loop(HYGIENE_ID, CALENDAR, start_number=1, t0=T0 - 0.3 * DAY, prior_looks=prior)
        loop.setup(0.55, 0.55, 0.55)
        loop.propose().gates().score(0.6, 0.6).unseen(0.62)
        assert loop.sim.card() is not None
        return loop.wait(30)
    finally:
        lr.loop_gates.unseen_cap = real_cap


# 5.2 D6: the hygiene loop's record: version 1 of the data seen at the start, then a re-export (2 days moved from the
# unseen days, 2 new days, none to a shadow) recorded at 3 looks, from try 1 (its version 2) on the chart
DATASET = (("seen", None, None, 0, lg.NOT_REPORTED, lg.NOT_REPORTED, lg.NOT_REPORTED, lg.NOT_REPORTED),
           ("changed", "split_moved", 2, 3, 2, 3, 2, 0))


def hygiene_store(pin_hash: str) -> "lg.Store":
    """The hygiene loop's dataset lines, folded by the real lineage code (hashes of synthetic version labels)."""
    events, old = [], None
    for i, (action, reason, version, looks_at, moved, carried, new, shadow) in enumerate(DATASET, 1):
        new_hash = lg.dataset_hash(pin_hash, f"export-{i}")
        events.append(("dataset", T0 + i, {"pin_hash": pin_hash, "action": action, "old": old, "new": new_hash,
                                           "segment": i, "reason": reason, "version": version, "looks_at": looks_at,
                                           "moved_from_unseen": moved, "looks_carried": carried, "new_items": new,
                                           "to_shadow": shadow, "shadow_waiting": False}))
        old = new_hash
    return lg.fold(lg.encode_events(events)[0])


def hygiene_of(loop: Loop, view: dict) -> dict:
    """5.2 D6: the collector's `hygiene` answer (lineage.hygiene_view, as loop_wiring._hygiene calls it): the run's
    looks (its prior looks plus its own: view["looks"]) under its pin, with the hygiene loop's segments."""
    pin_hash = loop.sim.s["run"]["pin_hash"]
    store = hygiene_store(pin_hash) if view["run_id"] == HYGIENE_ID else None
    spec = loop.sim.runner.spec
    return lg.hygiene_view(store, pin_hash, view["looks"]["unseen"], spec.splits["holdout"], spec.look_limits,
                           spec.item_noun_plural)


SCENARIOS = (  # (key, builder, ref mirror); the list's order is newest first
    ("setting-up", setting_up, "unknown"),
    ("mid-loop", mid_loop, "ok"),
    ("crash-streak", crash_streak, "ok"),
    ("pending", pending_best_of_3, "ok"),
    ("superseded", superseded, "ok"),
    ("approved", approved_and_stopped, "differs"),
    ("repeats", repeats_3, "ok"),  # RG
    ("slices", sliced_loop, "ok"),  # 5.2 D5: declared slices, a slice-guard turn-down, undeclared slices counted
    ("hygiene", hygiene_loop, "ok"),  # 5.2 D6: fresh set needed, a re-export's segment, carried looks
    ("outer", outer_loop, "ok"),  # 5.2 D4: its own task (arithmetic), so the calendar and pipeline histories stay
    ("plateau", plateau_stop, "ok"),  # s5-loops-list: older ended calendar runs (one card per task, its history)
    ("stopped-by-you", stopped_by_you, "ok"),
)


DETAIL_ONLY = {"slices", "hygiene"}  # 5.2 D5, D6: loop page fixtures only (the list's tasks and counts stay as pinned)


def list_item(view: dict) -> dict:
    """One row of `GET /api/agents/loops`, made only from the run's view model (the mapping C6 asks C5b to serve)."""
    now = view["story"]["now"]
    return {"run_id": view["run_id"], "name": view["loop"]["name"], "goal": view["loop"]["goal"],
            "noun_plural": view["loop"]["noun_plural"], "status": view["status"], "stop_reason": view["stop_reason"],
            "step": now["step"], "iteration": now["iteration"], "iterations": now["iterations"],
            "trying_version": now["trying_version"], "active_version": view["story"]["active"]["version"],
            "pending_version": view["story"]["needs"]["version"], "spent_usd": view["spent_usd"],
            "cost_cap_usd": view["cost_cap_usd"], "turndowns": view["streaks"]["turndowns"],
            "crashes": view["streaks"]["crashes"], "started_at": view["started_at"]}


def build() -> dict:
    loops, rows = {}, []
    for key, builder, mirror in SCENARIOS:
        loop = builder()
        view = lr.view_model(loop.sim.runner)
        # C5b's "plus the loop meta and the ref-mirror status": the repo's launch-repo name and the grader pin
        meta = {"repo": f"mc-loop-{view['loop']['name']}", "pin_commit": sha(f"pin:{view['run_id']}")[:40]}
        detail = {**view, "meta": meta, "ref_mirror": mirror}
        hygiene = hygiene_of(loop, view)  # 5.2 D6: the wiring's look warning and the worn advice it adds
        detail["hygiene"] = hygiene
        detail["story"] = {**view["story"], "advice": [*view["story"]["advice"],
                                                        *lr.worn_advice(view["run_id"], hygiene)]}
        loops[view["run_id"]] = {"key": key, "now": loop.sim.now, "detail": detail}
        if key not in DETAIL_ONLY:
            rows.append(list_item(view))
    return {"format": FORMAT, "generated_by": "tools/gen_loop_fixtures.py", "loops": loops, "list": rows}


def render(doc: dict) -> str:
    return json.dumps(doc, indent=1, sort_keys=True, allow_nan=False) + "\n"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    text = render(build())
    if argv == ["--check"]:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != text:
            print("frontend/src/loops/__fixtures__/loops.json is out of date: run tools\\gen_loop_fixtures.py")
            return 1
        print("loop fixtures are up to date")
        return 0
    if argv:
        print("usage: gen_loop_fixtures.py [--check]")
        return 2
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(text.encode("utf-8"))  # LF endings (frontend files are LF)
    print(f"wrote {OUT.relative_to(ROOT)} ({len(SCENARIOS)} loops)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
