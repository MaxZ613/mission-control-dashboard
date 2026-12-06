"""Fakes for the stage 5.1 C5a runner tests (core/agents/loop_runner.py): a loop.json, eval files, pre-gate facts and a
`Sim` that drives one LoopRunner the way C5b will (no processes, git, model calls or clocks: time is a number)."""

from __future__ import annotations

import hashlib
import json
import re

from core.agents import loop_runner as lr
from core.agents import loops
from core.agents.loops import EvalFile, EvalRun, ItemResult

PIN = "c" * 64
START = {"number": 5, "commit": "a" * 40, "tree_hash": "b" * 64}
T0 = 1_000_000.0
SPLIT_N = {"train": 3, "dev": 6, "holdout": 4}  # dev != holdout: n_dev/n_holdout shows
BANNED = re.compile(r"\b(train|dev|holdout)\b", re.IGNORECASE)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


ITEMS = {split: [sha(f"{split}{i}") for i in range(n)] for split, n in SPLIT_N.items()}


def loop_json(**over) -> str:
    doc = {"name": "cal", "goal": "Plan my week like I would", "item_noun": "day", "primary": "accuracy",
           "direction": "max", "baseline": "initial", "splits": dict(SPLIT_N), "rung": "5B",
           "budgets": {"cost_cap_usd": 8.0}, "models": {"proposer": "sonnet", "eval": "haiku"},
           "runs_candidate_code": False}
    doc.update(over)
    return json.dumps(doc)


def run_spec(loop: str | None = None, **over) -> dict:
    args = dict(run_id="run1", loop_json=loop or loop_json(), pin_hash=PIN, start=START, started_at=T0,
                first_estimates={"propose": 0.30, "eval:train": 0.01, "eval:dev": 0.01, "eval:holdout": 0.01})
    args.update(over)
    return lr.make_run_spec(**args)


def commit(i: int) -> str:
    return f"{i:040x}"


def tree(i: int) -> str:
    return sha(f"tree{i}")


def eval_file(split: str, scores, *, runs: int = 1, passes=None, checks=None, cost: float = 0.01,
              artifact: str | None = None, primary: str = "accuracy") -> EvalFile:
    """`scores`: one number for every item, a list per item, or a list of such lists (one per run)."""
    keys = ITEMS[split]
    per_run = []
    for r in range(runs):
        row = scores[r] if isinstance(scores, list) and scores and isinstance(scores[0], list) else scores
        if not isinstance(row, list):
            row = [row] * len(keys)
        prow = passes[r] if isinstance(passes, list) and passes and isinstance(passes[0], list) else passes
        if prow is None:
            prow = [s >= 0.5 for s in row]
        elif not isinstance(prow, list):
            prow = [prow] * len(keys)
        items = {k: ItemResult(float(s), bool(p)) for k, s, p in zip(keys, row, prow)}
        mean = float(row[0]) if len(set(row)) == 1 else sum(row) / len(row)  # exact when every item agrees
        per_run.append(EvalRun({primary: mean}, items, dict(checks or {}), {}))
    return EvalFile(split, tuple(per_run), cost, 1, artifact)


def facts(key: str, tree_hash: str | None, rung: str = "5B", /, **over) -> lr.PreGateFacts:
    path = "harness/skills/new.md" if rung == "5A" else "harness/rules.md"
    args = dict(changed_paths=(path,), new_modes=("100644",), grader_hash=PIN, tree_hash=tree_hash,
                line_counts={path[len("harness/"):]: (10, 40)},
                name_status=(("A" if rung == "5A" else "M", path),), numstat=((3, 1, path),), export_error=None)
    args.update(over)
    return lr.PreGateFacts(key, **args)


class Sim:
    """Drives one runner like C5b: every command and every input is kept (inputs can be replayed after a restart)."""

    def __init__(self, loop: str | None = None, runner: lr.LoopRunner | None = None, **run_over):
        self.loop = loop or loop_json()
        self.runner = runner or lr.LoopRunner.new(run_spec(self.loop, **run_over))
        self.rung = self.runner.spec.rung
        self.now = T0
        self.free = True
        self.out: list = []
        self.inputs: list = []
        self.launches = 0

    # plumbing
    def slots(self, role: str) -> bool:
        return self.free

    @property
    def s(self) -> dict:
        return self.runner.s

    @property
    def work(self) -> dict | None:
        return self.runner.s["work"]

    def tick(self, dt: float = 0.0) -> list:
        """`dt` seconds pass while this process runs the loop: the wall clock moves and (5.2 D8, E-7) the runner is told
        it ran that long, as the wiring does each tick."""
        self.now += dt
        if dt:
            self.runner.ran(dt)
        self.inputs.append(("tick", self.now, self.free, dt))  # (one input: the time it ran, then the tick)
        got = self.runner.tick(self.now, self.slots)
        self.out += got
        return got

    def ran(self, seconds: float) -> None:
        """E-7: the process ran the loop `seconds` more (the wall clock is not moved: see tick)."""
        self.inputs.append(("ran", self.now, self.free, seconds))  # (the shape of the other inputs: time, slots, ...)
        self.runner.ran(seconds)

    def send(self, event) -> list:
        self.inputs.append(("event", self.now, self.free, event))
        got = self.runner.handle(event, self.now, self.slots)
        self.out += got
        return got

    def of(self, kind) -> list:
        return [c for c in self.out if isinstance(c, kind)]

    def events(self, type_: str | None = None) -> list:
        return [c for c in self.out if isinstance(c, lr.EmitEvent) and (type_ is None or c.type == type_)]

    def feed(self) -> list[str]:
        return [c.text for c in self.out if isinstance(c, lr.Feed)]

    # one child at a time
    def launch(self) -> list:
        work = self.work
        assert work is not None and work["op"] == "child" and work["started"], work
        self.launches += 1
        return self.send(lr.ChildStarted(work["key"], f"L{self.launches}"))

    def end_eval(self, file: EvalFile | None = None, outcome: str = "ok", **kw) -> list:
        work = self.work
        assert work is not None and work["role"] == "eval", work
        if work["launch_id"] is None:
            self.launch()
        return self.send(lr.EvalEnded(self.work["key"], outcome, file, **kw))

    def end_proposer(self, i: int | None, ok: bool = True, cost: float = 0.30) -> list:
        work = self.work
        assert work is not None and work["role"] == "propose", work
        if work["launch_id"] is None:
            self.launch()
        return self.send(lr.ProposerEnded(self.work["key"], ok, commit(i) if i is not None else None, cost))

    def gates(self, tree_hash: str, **over) -> list:
        work = self.work
        assert work is not None and work["op"] == "pregates", work
        return self.send(facts(work["key"], tree_hash, self.rung, **over))

    # whole steps
    def setup(self, train: float = 0.5, dev=0.5, holdout=0.5, holdout_passes=None, dev_passes=None) -> None:
        if self.s["phase"] == "new":
            self.tick()
        self.end_eval(eval_file("train", train, artifact="failures/train.json"))
        self.end_eval(eval_file("dev", dev, runs=lr.K_RERUNS, passes=dev_passes))
        self.end_eval(eval_file("holdout", holdout, passes=holdout_passes))

    def candidate(self, i: int, train: float = 0.6, dev: float = 0.6, *, tree_hash: str | None = None,
                  checks=None, **facts_over) -> None:
        """Propose, gate and score one candidate on practice and check items (stops early when it is turned down)."""
        self.end_proposer(i)
        self.gates(tree_hash or tree(i), **facts_over)
        if self.cand_status() != "eval_train":
            return
        self.end_eval(eval_file("train", train, checks=checks))
        if self.cand_status() != "eval_dev":
            return
        self.end_eval(eval_file("dev", dev, checks=checks))

    def cand_status(self) -> str:
        return self.s["candidates"][-1]["status"]

    def holdout(self, scores=0.7, passes=None, checks=None) -> list:
        return self.end_eval(eval_file("holdout", scores, passes=passes, checks=checks))

    def card(self) -> dict | None:
        return self.runner.pending_card()


def replay(runner: lr.LoopRunner, inputs) -> list:
    out = []
    for item in inputs:
        if item[0] == "ran":
            runner.ran(item[3])
            continue
        free = item[2]
        slots = (lambda role, free=free: free)
        if item[0] == "tick":
            if len(item) > 3 and item[3]:
                runner.ran(item[3])
            out += runner.tick(item[1], slots)
        else:
            out += runner.handle(item[3], item[1], slots)
    return out


def roundtrip(runner: lr.LoopRunner) -> lr.LoopRunner:
    return lr.LoopRunner.load(json.loads(json.dumps(runner.record(), allow_nan=False)))


def check_feed_words(texts) -> None:
    for text in texts:
        assert not BANNED.search(text), text


__all__ = ["PIN", "START", "T0", "SPLIT_N", "ITEMS", "sha", "loop_json", "run_spec", "commit", "tree", "eval_file",
           "facts", "Sim", "replay", "roundtrip", "check_feed_words", "loops"]
