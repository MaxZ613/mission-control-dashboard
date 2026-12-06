"""Stage 5.1 C5a: the loop runner core, a pure state machine (docs/v5-stage5-1-plan.md §6, §7, §8.1-8.3).

One loop run is a `LoopRunner` over a plain, versioned, JSON-able state record. It has no I/O, no threads and no clock of
its own. It is driven by three entry points, each given the time (`now`, seconds) and a slot provider (`slots(role) ->
bool`: may a child of this role start now?):

- `tick(now, slots)`: checks the wall and starts the next piece of work.
- `handle(event, now, slots)`: an event fed in (a child started or was refused, a proposer or eval ended, the pre-gate
  facts were gathered, a Hello decision, the user's Stop).
- `restarted(alive, now, slots)`: after a restart (`load` of a saved record), with the launch ids still alive.
- `ran(seconds)` (5.2 D8, E-7): the caller's process ran the loop for `seconds` more (its monotonic clock). The time
  limit is the sum of these (`elapsed_s`, saved, so it survives a restart), never `now - started_at`: `now` is the wall
  clock, used only for the times shown (the feed, the stop). A clock jump changes nothing; what counts as running (a
  sleeping PC does not) is the caller's rule (loop_wiring.ELAPSED_GAP_S).

Each returns the commands out (`StartChild`, `KillChild`, `RunPreGates`, `RecordCard`, `SupersedeCard`, `CloseCard`,
`SetActive`, `EmitEvent`, `Feed`, `RaiseAlert`), which C5b carries out. The runner calls C4's pure functions
(`core/agents/loops.py`) for every gate and for the noise floor; C5b gathers their inputs (git, exports, eval files).

Rules worth knowing (decisions are in docs/briefs/s5-c5a-report.md):
- One piece of work at a time (sequential children); a step waits for a free slot and never crashes at the cap.
- The cost cap is checked before each child: spent + the step's estimate (median of earlier steps of its kind per run
  unit, else the run's fixed first estimate) must stay within the cap.
- Every eval child counts one look at its split when it starts; a repeat is skipped and never scored.
- Only the best candidate on the check items, and only if it beat its parent there, is scored on the unseen items.
- At most one pending promotion card; the active version moves only on an approval.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import statistics
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from core.agents import loops
from core.agents import loop_gates
from core.agents.loop_gates import GateResult
from core.agents.loops import EvalFile, LoopError

STATE_FORMAT = 1
K_RERUNS = 3  # plan §7: the parent's check re-runs at setup
MAX_CRASHES = 3  # plan §6.5: 3 crashes in a row stop the loop with one alert
UNSAVED_WAIT = "Waiting: the loop's record could not be saved, so the next step waits and is tried again"  # FX1 E4
DEFAULT_WALL_S = 4 * 3600
MIN_WALL_S = 60
MAX_WALL_S = 12 * 3600
MAX_ELAPSED_S = 1e9  # the elapsed sum's ceiling (it stops at the limit long before; this only keeps it finite)
MAX_FEED = 200
MAX_LOST_RERUNS = 1  # plan §6.7: a lost child is re-run once, then counted as a crash
STOP_REASONS = ("iterations", "plateau", "cost_cap", "wall", "user", "crashes",
                "unseen_used_up")  # 5.2 FX1: the pin's unseen looks reached the hard cap (loop_gates.unseen_cap)
ROLES = ("propose", "eval")
COST_KINDS = ("propose", "eval:train", "eval:dev", "eval:holdout")
# Default first-step estimates (before any step of a kind has a real cost). Plan Q3: a proposal is assumed $0.30 until
# C5b measures it; an eval item costs about $0.004 with haiku and $0.02 with sonnet (C0 a); opus is a guess (5x sonnet).
PROPOSE_ESTIMATE_USD = 0.30
EVAL_ITEM_USD = {"haiku": 0.004, "claude-haiku-5-5": 0.004, "sonnet": 0.02, "claude-sonnet-5-5": 0.02,
                 "opus": 0.10, "claude-opus-5-5": 0.10}
SHA256_RX = re.compile(r"[0-9a-f]{64}")
COMMIT_RX = loops.COMMIT_RX
RUN_ID_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
LAUNCH_ID_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
EVAL_OUTCOMES = ("ok", "error", "no_file", "harness_refused", "grader_refused",
                 "limit")  # 5.2 FX1 (D9 chaos F4): ended at the child time limit (a hung grader), not an error
MAX_VERSION = 999_999  # version numbers fit NUMBER_RX (1 to 6 digits), so a record always loads back
MAX_LOOKS = 10 ** 6
# The split names in keys and anything the UI sees (feed details): never train/dev/holdout (plan §8, review L1)
SPLIT_WORDS = {"train": "practice", "dev": "check", "holdout": "unseen"}
# 5.2 D2: repeat_kind, the new skip rule (after the practice score, before the check items); the runner's own, like
# check_score and best_of
GATE_NAMES = frozenset({*loop_gates.GATE_ORDER, "check_score", "best_of", "repeat_kind"})
ITERATION_OUTCOMES = ("card", "turned_down", "crash", "skipped", "dropped")
TERMINAL = frozenset({"scored", "turned_down", "skipped", "crashed", "not_picked", "carded", "dropped"})
NOISE_LABELS = ("better", "worse", "within_noise")


class RunnerError(ValueError):
    """A caller bug (a malformed event, run spec or state record). Never raised for anything a child produced."""


# --- events in --------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ChildStarted:
    key: str
    launch_id: str


@dataclass(frozen=True)
class ChildRefused:
    """The launcher refused the child at its cap (a race with the slot provider): the step waits for the next tick.
    5.2 FX1 fix round (E4): `unsaved` when the wiring refused it because the run's record could not be saved first
    (write-ahead): the same wait, in its own words."""
    key: str
    unsaved: bool = False


@dataclass(frozen=True)
class ProposerEnded:
    key: str
    ok: bool
    commit: str | None = None  # the candidate's snapshot (its commit)
    cost_usd: float | None = 0.0  # from the CLI result; None: unknown (C5b M-b: the step's estimate is charged)
    claimed: str | None = None  # 5.2 D2: the writer's claimed try kind (loop_gates.CLAIMED_KINDS; anything else: not given)


@dataclass(frozen=True)
class EvalEnded:
    """`outcome`: ok (with the parsed `eval_file`), error (exited non-zero), no_file (no valid file: read_eval_file
    refused it), harness_refused (an ExportError from the candidate's harness export: a scope turn-down) or
    grader_refused (an ExportError from the candidate's grader check at eval time: a tamper turn-down)."""
    key: str
    outcome: str
    eval_file: EvalFile | None = None
    cost_usd: float | None = 0.0  # only used when there is no eval file; None: unknown (the estimate is charged)
    message: str = ""  # C4's plain-words reason, for harness_refused and grader_refused


@dataclass(frozen=True)
class PreGateFacts:
    """What C5b gathered for the pre-gates of one candidate (plan §7 order: scope, tamper, repeat, budget, rung).
    `export_error`: ("grader" | "harness", C4's ExportError message) when that export was refused: a turn-down at tamper
    (grader) or scope (harness), never a crash. `grader_hash`/`tree_hash`/`line_counts` may then be empty."""
    key: str
    changed_paths: tuple = ()
    new_modes: tuple = ()
    grader_hash: str | None = None
    tree_hash: str | None = None
    line_counts: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    name_status: tuple = ()
    numstat: tuple = ()
    export_error: tuple[str, str] | None = None
    shape: Mapping[str, int] | None = None  # 5.2 D2: loop_gates.edit_shape's counts (None: not gathered)


@dataclass(frozen=True)
class Decision:
    """The user's Hello-signed answer on a promotion card."""
    card_id: str
    approved: bool


@dataclass(frozen=True)
class StopRequested:
    pass


# --- commands out -----------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class StartChild:
    """Start one child. `key` is unique per launch and is C5b's idempotency token (a restart re-sends a StartChild whose
    ChildStarted never arrived, with the same key). Proposers get `parent` (its number, commit, practice and check
    scores and the practice failure artifact); evals get the `split` and the `repeat` count."""
    key: str
    role: str
    version: int | None  # the version scored (eval); None for a proposer (the version doesn't exist yet)
    commit: str  # the commit scored (eval), or the parent's commit to propose from
    split: str | None
    repeat: int
    iteration: int
    parent: Mapping[str, Any] | None = None
    ceiling: str | None = None  # 5.2 D4: a free check's name (loop.json's ceiling_checks): the grader's --ceiling NAME


@dataclass(frozen=True)
class KillChild:
    key: str
    launch_id: str | None  # None: the launch was asked for but not confirmed; cancel it by key


@dataclass(frozen=True)
class RunPreGates:
    key: str
    commit: str
    parent_commit: str


@dataclass(frozen=True)
class RecordCard:
    card: Mapping[str, Any]


@dataclass(frozen=True)
class SupersedeCard:
    card_id: str
    by_card_id: str


@dataclass(frozen=True)
class CloseCard:
    card_id: str
    outcome: str  # approved | rejected


@dataclass(frozen=True)
class SetActive:
    """The dashboard's active version moved (state only here; C5b mirrors refs/heads/mc-loop/active)."""
    version: int
    commit: str
    tree_hash: str


@dataclass(frozen=True)
class EmitEvent:
    type: str
    fields: Mapping[str, Any]


@dataclass(frozen=True)
class Feed:
    text: str
    details: Mapping[str, Any]


@dataclass(frozen=True)
class RaiseAlert:
    text: str
    details: Mapping[str, Any]


Slots = Callable[[str], bool]


# --- the strict state schema ------------------------------------------------------------------------------------------------
NUM, INT, STR, BOOL, SCALAR = "num", "int", "str", "bool", "scalar"


def _opt(spec):
    return ("opt", spec)


def _list(spec, most):
    return ("list", spec, most)


def _map(key_rx, spec, most):
    return ("map", key_rx, spec, most)


def _enum(*values):
    return ("enum", frozenset(values))


SHA = ("rx", SHA256_RX)
COMMIT = ("rx", COMMIT_RX)
KEY_RX = re.compile(r"w[0-9]{1,7}\.[a-z0-9.]{1,40}")
DETAIL_KEY_RX = re.compile(r"[a-z][a-z_]{0,23}")
NUMBER_RX = re.compile(r"[1-9][0-9]{0,5}")
SPLIT = _enum(*loops.SPLITS)
SPLIT_INTS = {s: INT for s in loops.SPLITS}
SPLIT_NUMS = {s: _opt(NUM) for s in loops.SPLITS}
MAX_ITEMS = loops.MAX_EVAL_ITEMS

VERSION_REF = {"number": INT, "commit": COMMIT, "tree_hash": SHA}
RUN_SCHEMA = {
    "run_id": ("rx", RUN_ID_RX), "loop_json": STR, "pin_hash": SHA, "start": VERSION_REF, "iterations": INT,
    "best_of": INT, "cost_cap_usd": NUM, "plateau": INT, "loop_wall_s": INT, "repeats": INT,
    "first_estimates": {k: NUM for k in COST_KINDS}, "started_at": NUM,
    "known_versions": _list({"number": INT, "tree_hash": SHA}, 10000), "prior_looks": SPLIT_INTS,
    "baseline": _opt({"number": INT, **{s: NUM for s in loops.SPLITS}}),
    # 5.2 D1: the lineage store's next number for the repo (None: not known, or saved before D1); a new version's
    # number is at least this, so one number names one version per repo
    "number_floor": _opt(INT),
}
GATE_NUMBER_KEY_RX = re.compile(r"[a-z][a-z0-9_]{0,39}")
MAX_GATE_NUMBERS = 24
# 5.2 D1: a gate's numbers (GateResult.numbers) are kept with its verdict (None: saved before D1, or none given)
GATE_SCHEMA = {"gate": STR, "passed": BOOL, "reason": STR, "code": STR,
               "numbers": _opt(_map(GATE_NUMBER_KEY_RX, NUM, MAX_GATE_NUMBERS))}
# 5.2 D2: a version's typed self-improvement record (None: saved before D2). `at` orders what was decided when (one
# counter per run, `sim_clock`): the writer's frame shows a field only if it was decided before the version's first look
# at the unseen items (loop_wiring.tried_doc). Slice names are the grader's (loops.METRIC_RX), kept here for the frame and
# the skip rule only: the lineage, the events and the answers carry their count, never a name (plan §11).
SIM_FIELDS = ("claimed", "derived", "train", "dev", "look")
SLICE = ("rx", loops.METRIC_RX)
SIM_SCHEMA = {
    "claimed": _opt(_enum(*loop_gates.CLAIMED_KINDS)), "derived": _opt(_enum(*loop_gates.TRY_KINDS)),
    "mismatch": _opt(BOOL), "shape": _opt({k: INT for k in loop_gates.SHAPE_KEYS}),
    "practice_slices": _opt(_map(loops.METRIC_RX, NUM, loops.MAX_NAMES)),
    "targets": _opt(_list(SLICE, loop_gates.MAX_TARGETS)),
    "check_mean": _opt(NUM), "check_runs": _opt(INT), "check_label": _opt(_enum(*loop_gates.CHECK_LABELS)),
    "at": {k: _opt(INT) for k in SIM_FIELDS},
}
# 5.2 D5: per split, what one scoring of a version reported besides its score: its DECLARED slices' means over the runs
# (names as loop.json declares them; kept for the gates and the weakness view only: the lineage, the events and the
# answers at semi and full carry indexes, never a name), each slice's item count when the grader gives it, and its cost
# per run (the eval file's cost / its runs: the cost and quality rule's input)
SPLIT_STATS = {"slices": _map(loops.METRIC_RX, NUM, loops.MAX_NAMES),
               "items": _opt(_map(loops.METRIC_RX, INT, loops.MAX_NAMES)), "run_cost": NUM}
# 5.2 BR: the start version's unseen scores from an earlier scoring under the same grader pin, data and settings (the
# wiring's own store: only the collector's own grader runs, sealed; loop_wiring._reusable). With it the setup takes no
# unseen look: the stored score, per-item averages, first-run passes and the unseen stats stand in for a fresh scoring,
# exactly as one would have set them. `run` is the source run's number on the loop page (None: not known). The runner
# checks the parts it can see again (tree, R, pin, eval model, item count) and scores afresh on any mismatch.
REUSE_SCHEMA = {"run_id": ("rx", RUN_ID_RX), "run": _opt(INT), "tree_hash": SHA, "repeats": INT, "pin_hash": SHA,
                "eval_model": STR, "dataset": _opt(SHA),  # (the D6 dataset version the scores were made on; None: none)
                "score": NUM, "items": _map(SHA256_RX, NUM, MAX_ITEMS),
                "passes": _map(SHA256_RX, BOOL, MAX_ITEMS), "stats": _opt(SPLIT_STATS)}
RUN_SCHEMA["reuse"] = _opt(REUSE_SCHEMA)  # (None: score the start version on the unseen items, as before BR)
VERSION_SCHEMA = {
    "number": INT, "commit": COMMIT, "tree_hash": _opt(SHA), "parent": _opt(INT), "iteration": INT,
    "status": _enum("start", "candidate", "turned_down", "crashed", "not_picked", "carded", "superseded", "approved",
                    "rejected", "dropped"),
    "scores": SPLIT_NUMS, "holdout_items": _opt(_map(SHA256_RX, NUM, MAX_ITEMS)),
    "holdout_passes": _opt(_map(SHA256_RX, BOOL, MAX_ITEMS)), "artifact": _opt(STR),
    "judgement": _opt({"improvement": NUM, "bar": NUM, "label": _enum(*NOISE_LABELS), "against": INT}),
    "gate": _opt(GATE_SCHEMA), "lines": _list(GATE_SCHEMA, 20), "cost": NUM, "sim": _opt(SIM_SCHEMA),
    "stats": _opt({s: _opt(SPLIT_STATS) for s in loops.SPLITS}),  # 5.2 D5 (None: saved before D5)
}
CANDIDATE_SCHEMA = {
    "index": INT, "commit": _opt(COMMIT), "number": _opt(INT), "cost": NUM,
    "claimed": _opt(_enum(*loop_gates.CLAIMED_KINDS)),  # 5.2 D2: the writer's claimed kind, until its version is made
    "status": _enum("proposing", "gating", "eval_train", "eval_dev", "holdout", "scored", "turned_down", "skipped",
                    "crashed", "not_picked", "carded", "dropped"),
}
WORK_SCHEMA = {
    "key": ("rx", KEY_RX), "op": _enum("child", "pregates"), "role": _opt(_enum(*ROLES)), "split": _opt(SPLIT),
    "units": INT, "cand": _opt(INT), "version": _opt(INT), "commit": COMMIT, "launch_id": _opt(("rx", LAUNCH_ID_RX)),
    "lost": INT, "estimate": NUM, "started": BOOL, "held": BOOL,
    "ceiling": _opt(SLICE),  # 5.2 D4: a free check's name (None: any other work; absent before D4)
}
# 5.2 D4 (plan §7): the free no-AI checks' results at setup, in loop.json's order: the check's index (1-based; the name
# stays in the spec), ok (scored, and free: no model call, no cost), not_free (the file named a model call or a cost: not
# used) or failed (no valid result; a failed check never stops the run). `score` is the primary metric's mean on the
# check items (the chart's line), `item_mean` the mean item score (the scale of the noise rule and the headroom band)
CEILING_STATUSES = ("ok", "not_free", "failed")
CEILING_SCHEMA = {"check": INT, "status": _enum(*CEILING_STATUSES), "score": _opt(NUM), "item_mean": _opt(NUM)}
CARD_SCHEMA = {
    "id": STR, "version": INT, "parent": INT, "against": INT, "improvement": NUM, "bar": NUM, "items": INT,
    "looks": INT, "cost": NUM, "gates": _list(GATE_SCHEMA, 20), "replaces": _opt(STR),
    "status": _enum("pending", "superseded", "approved", "rejected"),
}
COST_SCHEMA = {"key": STR, "kind": _enum(*COST_KINDS), "units": INT, "estimate": NUM, "actual": NUM, "iteration": INT,
               "sample": BOOL}  # sample: a step that finished with a real cost (only those feed the estimate)
FEED_SCHEMA = {"at": NUM, "text": STR, "details": _map(DETAIL_KEY_RX, SCALAR, 24)}
STATE_SCHEMA = {
    "format": INT, "run": RUN_SCHEMA, "phase": _enum("new", "setup", "iterating", "stopped"), "seq": INT,
    "iteration": INT, "in_iteration": BOOL, "picked": BOOL, "winner": _opt(INT), "parent": INT, "work": _opt(WORK_SCHEMA),
    "candidates": _list(CANDIDATE_SCHEMA, 3), "versions": _map(NUMBER_RX, VERSION_SCHEMA, 10000), "active": INT,
    "cards": _list(CARD_SCHEMA, 1000), "spent": NUM, "cost_mark": NUM, "costs": _list(COST_SCHEMA, 100000),
    "looks": _map(SHA256_RX, SPLIT_INTS, 100),
    "noise": _opt({"dev_means": _list(NUM, loops.MAX_RUNS), "dev_passes": _list(_map(SHA256_RX, BOOL, MAX_ITEMS),
                                                                                 loops.MAX_RUNS),
                   # 5.2 D5: each K check re-run's declared slice scores (the slice guard's sigma per slice)
                   "dev_slices": _list(_map(loops.METRIC_RX, NUM, loops.MAX_NAMES), loops.MAX_RUNS)}),
    "turndowns": INT, "crashes": INT, "stop_reason": _opt(_enum(*STOP_REASONS)), "stopped_at": _opt(NUM),
    "alert_raised": BOOL, "waiting": BOOL,
    "killed": _list({"key": STR, "kind": _enum(*COST_KINDS), "units": INT, "estimate": NUM, "iteration": INT,
                     "launch_id": _opt(("rx", LAUNCH_ID_RX)), "charged": NUM}, 100),
    "feed": _list(FEED_SCHEMA, MAX_FEED),
    "iterations_log": _list({"iteration": INT, "outcome": _enum(*ITERATION_OUTCOMES), "tried": INT,
                             "picked": _opt(INT), "parent": INT}, 1000),
    "seen": _map(SHA256_RX, INT, 20000), "next_number": INT, "last_bar": _opt(NUM),
    "elapsed_s": NUM,  # 5.2 D8 (E-7): the seconds the loop ran, summed over every process that ran it
    "sim_clock": INT,  # 5.2 D2: the counter that orders the SIM fields (`SIM_SCHEMA["at"]`)
    "ceilings": _list(CEILING_SCHEMA, loops.CEILING_MAX),  # 5.2 D4 (absent before D4: none)
    "slices_ignored": INT,  # 5.2 D5: the most undeclared slice names one eval file reported (dropped; 0 before D5)
    "reused": BOOL,  # 5.2 BR: the setup took the start version's unseen scores from `run.reuse` (False before BR)
}


def _conform(value, spec, where: str) -> None:
    """Refuse anything that is not exactly `spec`: unknown or missing keys, wrong types, bools as numbers, NaN."""
    def bad(what: str):
        raise RunnerError(f"The loop run's saved state is not valid ({where}: {what}).")
    if isinstance(spec, dict):
        if not isinstance(value, dict) or set(value) != set(spec):
            bad("not exactly the known keys")
        for key, sub in spec.items():
            _conform(value[key], sub, f"{where}.{key}")
        return
    if spec == NUM:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            bad("not a finite number")
    elif spec == INT:
        if type(value) is not int:
            bad("not a whole number")
    elif spec == STR:
        if not isinstance(value, str) or len(value) > 20000:
            bad("not a string")
    elif spec == BOOL:
        if type(value) is not bool:
            bad("not true or false")
    elif spec == SCALAR:
        if value is not None and not isinstance(value, (str, bool, int)) and not (
                isinstance(value, float) and math.isfinite(value)):
            bad("not a plain value")
        if isinstance(value, str) and len(value) > 400:
            bad("too long")
    elif spec[0] == "opt":
        if value is not None:
            _conform(value, spec[1], where)
    elif spec[0] == "list":
        if not isinstance(value, list) or len(value) > spec[2]:
            bad("not a list in range")
        for i, item in enumerate(value):
            _conform(item, spec[1], f"{where}[{i}]")
    elif spec[0] == "map":
        if not isinstance(value, dict) or len(value) > spec[3]:
            bad("not an object in range")
        for key, item in value.items():
            if not isinstance(key, str) or not spec[1].fullmatch(key):
                bad("a key of the wrong shape")
            _conform(item, spec[2], f"{where}[{key[:12]}]")
    elif spec[0] == "enum":
        if not isinstance(value, str) or value not in spec[1]:
            bad("not a known value")
    elif spec[0] == "rx":
        if not isinstance(value, str) or not spec[1].fullmatch(value):
            bad("not of the right shape")
    else:  # pragma: no cover - a schema bug
        raise AssertionError(spec)


def _finite(value, lo: float = 0.0, hi: float = 1e9) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and lo <= value <= hi


# --- the run spec (the Hello-approved launch's typed params, plan §6.1) -----------------------------------------------------
def default_first_estimates(spec: loops.LoopSpec) -> dict[str, float]:
    """The fixed estimate of a kind's first step, per run unit (plan §6.5): a proposal $0.30; an eval run = items x the
    eval model's measured cost per item."""
    per_item = EVAL_ITEM_USD[spec.eval_model]
    return {"propose": PROPOSE_ESTIMATE_USD,
            **{f"eval:{s}": round(per_item * spec.splits[s], 6) for s in loops.SPLITS}}


def make_run_spec(*, run_id: str, loop_json: str, pin_hash: str, start: Mapping[str, Any], started_at: float,
                  iterations: int | None = None, best_of: int | None = None, cost_cap_usd: float | None = None,
                  plateau: int | None = None, loop_wall_s: int = DEFAULT_WALL_S,
                  first_estimates: Mapping[str, float] | None = None, known_versions=(),
                  prior_looks: Mapping[str, int] | None = None, baseline: Mapping[str, Any] | None = None,
                  repeats: int = 1, number_floor: int | None = None, reuse: Mapping[str, Any] | None = None) -> dict:
    """The run's spec as a record, with loop.json's budgets as defaults. Refuses values out of the plan's ranges.
    RG: `repeats` (R, 1 to 3) is how many times the start version and every candidate are scored on the unseen items.
    5.2 D1: `number_floor` is the lineage store's next number for the repo: new versions are numbered from at least it.
    5.2 BR: `reuse` is the start version's stored unseen scores (REUSE_SCHEMA), from the wiring's own store only."""
    try:
        spec = loops.parse_loop_spec(loop_json.encode("utf-8") if isinstance(loop_json, str) else b"\0")
    except LoopError as exc:
        raise RunnerError(str(exc)) from None
    run = {
        "run_id": run_id, "loop_json": loop_json, "pin_hash": pin_hash,
        "start": {"number": start.get("number"), "commit": start.get("commit"), "tree_hash": start.get("tree_hash")},
        "iterations": spec.budgets["iterations"] if iterations is None else iterations,
        "best_of": spec.best_of if best_of is None else best_of,
        "cost_cap_usd": float(spec.budgets["cost_cap_usd"] if cost_cap_usd is None else cost_cap_usd),
        "plateau": spec.budgets["plateau"] if plateau is None else plateau,
        "loop_wall_s": loop_wall_s,
        "repeats": repeats,
        "first_estimates": {k: float(v) for k, v in (first_estimates or default_first_estimates(spec)).items()},
        "started_at": float(started_at) if _finite(started_at, -1e12, 1e12) else started_at,
        "known_versions": [dict(v) for v in known_versions],
        "prior_looks": dict(prior_looks or {s: 0 for s in loops.SPLITS}),
        "baseline": dict(baseline) if baseline is not None else None,
        "number_floor": number_floor,
        "reuse": copy.deepcopy(dict(reuse)) if reuse is not None else None,
    }
    _check_run(run)
    return run


def _check_run(run) -> loops.LoopSpec:
    _conform(run, RUN_SCHEMA, "run")
    try:
        spec = loops.parse_loop_spec(run["loop_json"].encode("utf-8"))
    except LoopError as exc:
        raise RunnerError(str(exc)) from None
    checks = [
        (1 <= run["iterations"] <= 50, "iterations are not 1 to 50"),
        (1 <= run["best_of"] <= 3, "best_of is not 1, 2 or 3"),
        (0.5 <= run["cost_cap_usd"] <= 200, "the cost cap is not $0.50 to $200"),
        (1 <= run["plateau"] <= 20, "the plateau is not 1 to 20"),
        (MIN_WALL_S <= run["loop_wall_s"] <= MAX_WALL_S, "loop_wall_s is not 1 minute to 12 hours"),
        (1 <= run["repeats"] <= loop_gates.MAX_REPEATS, "the runs per candidate are not 1, 2 or 3"),
        (all(_finite(v, 0, 1000) for v in run["first_estimates"].values()), "an estimate is out of range"),
        (run["start"]["number"] >= 1, "the start version's number is not positive"),
        (all(v["number"] >= 1 for v in run["known_versions"]), "a known version's number is not positive"),
        (run["number_floor"] is None or run["number_floor"] >= 1, "the number floor is not positive"),
        # every version this run can make must still fit: at most iterations x best_of new numbers
        (_last_number(run) + run["iterations"] * run["best_of"] <= MAX_VERSION, "the version numbers would pass 999,999"),
        (all(0 <= n <= MAX_LOOKS for n in run["prior_looks"].values()), "a look count is out of range"),
    ]
    for ok, what in checks:
        if not ok:
            raise RunnerError(f"The loop run's spec is not valid: {what}.")
    return spec


def _last_number(run: Mapping[str, Any]) -> int:
    """The highest number this run must number past: the start, the known versions and (D1) the lineage's floor - 1."""
    floor = run["number_floor"]
    return max([run["start"]["number"], *(v["number"] for v in run["known_versions"]),
                *([floor - 1] if floor is not None else [])])


# --- fixed reason labels (the events' `reason`, plan §6.6 L2) -------------------------------------------------------------
# (gate, the start of C4's reason) -> a fixed label. Checked in order; the first match wins.
REASON_CODES = (
    ("scope", "Edited files outside harness/", "outside_harness"),
    ("scope", "Added Claude settings", "claude_settings"),
    ("scope", "Added a link or a submodule", "link_or_submodule"),
    ("scope", "Could not read the version's harness", "harness_export_refused"),
    ("tamper", "Grader files changed", "grader_changed"),
    ("repeat", "Same as version", "repeat"),
    ("budget", "Too many files", "too_many_files"),
    ("budget", loop_gates.LIBRARY_FULL, "library_full"),
    ("budget", "Too long: over the size budget (one file", "file_too_long"),
    ("budget", "Too long: over the size budget", "too_long"),
    ("budget", "Too long: a line", "line_too_long"),
    ("rung", "Skill library is add-only", "add_only"),
    ("rung", "Patch too big", "patch_too_big"),
    ("hard_checks", "It broke the rule", "failed_check"),
    ("check_score", "Not better", "not_better_on_check"),
    ("noise_floor", "Could not judge", "could_not_judge"),
    ("noise_floor", "Better by", "within_noise"),
    ("noise_floor", "Not better", "not_better"),
    ("paired", "Could not judge", "could_not_judge"),
    ("paired", "All ties", "all_ties"),
    ("paired", "Not better on average", "not_better"),
    ("paired", "Better on average", "within_noise"),
    ("paired", "Only ", "too_few_changed"),
    ("paired", "Not better on enough", "not_on_enough_items"),
    ("item_check", "Could not judge", "could_not_judge"),
    ("item_check", "Broke", "broke_items"),
    ("best_of", "Not picked", "not_picked"),
    ("repeat_kind", "Skipped", "repeat_kind"),  # 5.2 D2
    ("cost_quality", "Costs ", "cost_bar"),  # 5.2 D5: costlier per run, and not past the larger bar
    ("slice_guard", "Could not judge", "could_not_judge"),
    ("slice_guard", "Made slice", "slice_worse"),  # 5.2 D5: a declared slice got worse past its allowance
)


REASON_LABELS = frozenset({"passed", *GATE_NAMES, *(code for _, _, code in REASON_CODES)})


def reason_code(result: GateResult) -> str:
    """The fixed label for a failed gate (C5b's schema allowlists these). Unknown wording falls back to the gate name."""
    for gate, prefix, code in REASON_CODES:
        if result.gate == gate and result.reason.startswith(prefix):
            return code
    return result.gate


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:] if text[:1].isupper() and text[1:2].islower() else text


def _money(value: float) -> str:
    return f"${value:,.2f}"


# --- the runner -------------------------------------------------------------------------------------------------------------
class LoopRunner:
    def __init__(self, state: dict, spec: loops.LoopSpec, loaded: bool = False):
        self.s = state
        self.spec = spec
        self._loaded = loaded  # not saved: after a load, nothing starts until restarted() has run (review M3 b)
        self._out: list = []
        self._now = 0.0

    # construction and persistence
    @classmethod
    def new(cls, run: Mapping[str, Any]) -> "LoopRunner":
        run = copy.deepcopy(dict(run))
        run.setdefault("reuse", None)  # 5.2 BR: a spec made without the field scores the start version as before
        spec = _check_run(run)
        start = run["start"]
        seen = {v["tree_hash"]: v["number"] for v in run["known_versions"]}
        seen[start["tree_hash"]] = start["number"]
        state = {
            "format": STATE_FORMAT, "run": run, "phase": "new", "seq": 0, "iteration": 0, "in_iteration": False,
            "picked": False, "winner": None, "parent": start["number"], "work": None, "candidates": [],
            "versions": {str(start["number"]): _new_version(start["number"], start["commit"], start["tree_hash"],
                                                            None, 0, "start")},
            "active": start["number"], "cards": [], "spent": 0.0, "cost_mark": 0.0, "costs": [],
            "looks": {run["pin_hash"]: {s: 0 for s in loops.SPLITS}}, "noise": None, "turndowns": 0, "crashes": 0,
            "stop_reason": None, "stopped_at": None, "alert_raised": False, "waiting": False, "killed": [],
            "feed": [], "iterations_log": [], "seen": seen, "next_number": _last_number(run) + 1, "last_bar": None,
            "elapsed_s": 0.0, "sim_clock": 0, "ceilings": [], "slices_ignored": 0, "reused": False,
        }
        return cls(state, spec)

    @classmethod
    def load(cls, record: Mapping[str, Any]) -> "LoopRunner":
        """The strict loader for a saved record (read back after a restart)."""
        state = copy.deepcopy(record)
        if isinstance(state, dict) and isinstance(state.get("run"), dict) and "repeats" not in state["run"]:
            state["run"]["repeats"] = 1  # RG: a record saved before repeats existed scored each version once
        if isinstance(state, dict) and isinstance(state.get("run"), dict) and "number_floor" not in state["run"]:
            state["run"]["number_floor"] = None  # 5.2 D1: a record saved before D1 numbered from its known versions
        _gate_numbers_default(state)
        _elapsed_default(state)
        _sim_default(state)
        _outer_default(state)
        _d5_default(state)
        _br_default(state)
        spec = check_state(state)
        return cls(state, spec, loaded=True)

    def record(self) -> dict:
        return copy.deepcopy(self.s)

    # entry points
    def ran(self, seconds: float) -> None:
        """5.2 D8 (E-7): the caller ran this loop for `seconds` more (a monotonic clock's step within one process; the
        time between processes is never given). Added to the saved sum; a stopped run's sum stays as it stopped. The time
        limit is checked on the next entry point (nothing is sent from here)."""
        if not _finite(seconds, 0.0, 1e9):
            raise RunnerError("The time the loop ran is not a finite number of seconds.")
        if self.s["phase"] != "stopped":
            self.s["elapsed_s"] = min(float(self.s["elapsed_s"]) + float(seconds), MAX_ELAPSED_S)

    def tick(self, now: float, slots: Slots) -> list:
        self._begin(now)
        if self._loaded:  # wait for restarted(): its `alive` decides what was lost
            return self._end()
        if self.s["work"] is not None:
            self.s["work"]["held"] = False
        self._advance(slots)
        return self._end()

    def handle(self, event, now: float, slots: Slots) -> list:
        self._begin(now)
        handler = {
            ChildStarted: self._on_started, ChildRefused: self._on_refused, ProposerEnded: self._on_proposer_ended,
            EvalEnded: self._on_eval_ended, PreGateFacts: self._on_facts, Decision: self._on_decision,
            StopRequested: self._on_stop,
        }.get(type(event))
        if handler is None:
            raise RunnerError("Not a loop runner event.")
        handler(event)
        if not self._loaded:  # after a load, ends are recorded but nothing starts until restarted()
            self._advance(slots)
        return self._end()

    def restarted(self, alive, now: float, slots: Slots) -> list:
        """After `load`, and after C5b has delivered the end events of children that finished while the app was down:
        a child whose launch id is not in `alive` was lost; it is re-run once, then counted a crash. Work asked for but
        never confirmed is asked for again with the same key (C5b de-duplicates by key)."""
        self._begin(now)
        self._loaded = False
        alive = set(alive)
        # A killed child that is not alive after the restart will not report (C5b delivers the ends of children that
        # finished while the app was down BEFORE calling restarted, and computes `alive` after): its held-back
        # estimate is charged as spent, since it may have spent it (review M2).
        kept = []
        for entry in self.s["killed"]:
            if entry["launch_id"] is not None and entry["launch_id"] in alive:
                kept.append(entry)
            elif entry["estimate"] > 0:
                self._record_cost(entry["key"], entry["kind"], entry["units"], entry["estimate"], entry["estimate"],
                                  entry["iteration"])
        self.s["killed"] = kept
        work = self.s["work"]
        if work is not None and work["started"] and self.s["phase"] != "stopped":
            if work["op"] == "pregates":
                self._out.append(RunPreGates(work["key"], work["commit"], self._version(self.s["parent"])["commit"]))
            elif work["launch_id"] is None:
                # asked for again under the same key; if two launches end under it, the second end's cost still
                # counts (review M3 c): remembered with nothing held back
                self._remember(work, 0.0, 0.0)
                self._out.append(self._start_command(work))
            elif work["launch_id"] not in alive:
                self._on_lost(work)
        if self.s["phase"] != "new":  # a run that never ticked starts on its first tick, not on a restart
            self._advance(slots)
        return self._end()

    # helpers: time, output
    def _begin(self, now: float) -> None:
        if not _finite(now, -1e12, 1e12):
            raise RunnerError("The time given to the loop runner is not a finite number.")
        self._now = float(now)
        self._out = []

    def _end(self) -> list:
        out, self._out = self._out, []
        return out

    def _feed(self, text: str, **details) -> None:
        entry = {"at": self._now, "text": text, "details": {k: v for k, v in details.items() if v is not None}}
        self.s["feed"] = (self.s["feed"] + [entry])[-MAX_FEED:]
        self._out.append(Feed(text, dict(entry["details"])))

    def _emit(self, type_: str, **fields) -> None:
        self._out.append(EmitEvent(type_, {"run_id": self.s["run"]["run_id"], **fields}))

    def _label(self, split: str) -> str:
        return loops.split_label(self.spec, split)

    def _version(self, number: int) -> dict:
        return self.s["versions"][str(number)]

    def pending_card(self) -> dict | None:
        return next((c for c in self.s["cards"] if c["status"] == "pending"), None)

    # the driver
    def _advance(self, slots: Slots) -> None:
        for _ in range(64):  # every pass either waits, stops, or moves the run forward; bounded for safety
            s = self.s
            if s["phase"] == "stopped":
                return
            if s["phase"] == "new":
                s["phase"] = "setup"
                run = s["run"]
                self._emit("loop.started", version=run["start"]["number"], iterations=run["iterations"],
                           best_of=run["best_of"], cost_cap_usd=run["cost_cap_usd"])
                self._feed(f"Started: improving version {run['start']['number']} for up to {run['iterations']} "
                           f"tries; cost cap {_money(run['cost_cap_usd'])}", run_id=run["run_id"])
            if s["elapsed_s"] >= s["run"]["loop_wall_s"]:  # E-7: the time it ran, never the wall clock
                self._stop("wall")
                return
            work = s["work"]
            if work is not None:
                if not work["started"] and not work["held"]:
                    self._try_start(work, slots)
                return
            self._plan_next()
        raise AssertionError("the loop runner did not settle")  # pragma: no cover

    def _new_work(self, op: str, label: str, *, role=None, split=None, units=1, cand=None, version=None,
                  commit: str, ceiling: str | None = None) -> None:
        self.s["seq"] += 1
        self.s["work"] = {"key": f"w{self.s['seq']}.{label}", "op": op, "role": role, "split": split, "units": units,
                          "cand": cand, "version": version, "commit": commit, "launch_id": None, "lost": 0,
                          "estimate": 0.0, "started": False, "held": False, "ceiling": ceiling}

    def _units(self, split: str, setup: bool = False) -> int:
        """The runs of one eval step: K re-runs of the start version on the check items (setup only), R repeats on the
        unseen items for the start version and every candidate (RG), else one."""
        if split == "holdout":
            return self.s["run"]["repeats"]
        return K_RERUNS if setup and split == "dev" else 1

    def _kind(self, work: dict) -> str:
        return "propose" if work["role"] == "propose" else f"eval:{work['split']}"

    def estimate(self, kind: str, units: int) -> float:
        """The median of earlier steps of this kind (per run unit), else the run's fixed first estimate. Only steps that
        finished with a real cost count: a crash, a kill or an unknown (zero) cost would drag the estimate down."""
        history = [c["actual"] / c["units"] for c in self.s["costs"] if c["kind"] == kind and c["sample"]]
        per_unit = statistics.median(history) if history else self.s["run"]["first_estimates"][kind]
        return per_unit * units

    def reserved(self) -> float:
        """The estimates of killed children whose cost has not arrived yet (it still counts when it does)."""
        return sum(entry["estimate"] for entry in self.s["killed"])

    def unseen_looks(self) -> int:
        """5.2 FX1: the unseen looks taken under this run's grader pin: the repo's record of earlier runs and A/Bs when
        the run started, plus this run's own."""
        s = self.s
        return int(s["looks"][s["run"]["pin_hash"]]["holdout"]) + int(s["run"]["prior_looks"]["holdout"])

    def unseen_cap(self) -> int:
        """5.2 FX1: the pin's hard cap on unseen looks (D6's fresh-set number for this loop)."""
        return loop_gates.unseen_cap(self.spec.splits["holdout"], self.spec.look_limits)

    def _used_up(self, work: dict) -> bool:
        """5.2 FX1: an unseen scoring that would pass the pin's cap never starts (the start version's at setup, a picked
        candidate's, or a re-run of a lost one): the run stops with the fixed reason, so no card can follow. A picked
        candidate keeps its practice and check scores (it was never scored on the unseen items)."""
        if work["role"] != "eval" or work["split"] != "holdout" or work.get("ceiling") is not None:
            return False
        if loop_gates.unseen_room(self.unseen_looks(), work["units"], self.unseen_cap()):
            return False
        s = self.s
        if work["cand"] is not None:
            cand = s["candidates"][work["cand"] - 1]
            cand["status"] = "scored"  # back to where the pick left it: scored on practice and check only
            s["work"] = None
            words = loop_gates.unseen_words(self.unseen_looks(), self.unseen_cap(), self._unseen_need(),
                                            self.spec.item_noun_plural)
            self._feed(f"Version {cand['number']} not scored on {self._label('holdout')}: {_lower_first(words)}",
                       version=cand["number"], reason="unseen_used_up", looks=self.unseen_looks(),
                       cap=self.unseen_cap())
        self._stop("unseen_used_up")
        return True

    def _unseen_need(self) -> str:
        """FX1 fix round (E2): what the next unseen scoring needs, in words: the setup's (the start version's) or a
        try's R runs."""
        what = "the setup needs" if self.s["phase"] == "setup" else "a try needs"
        return f"{what} {self._units('holdout')}"

    # 5.2 BR: the setup reuses the start version's stored unseen scores
    def _reusable(self, start: dict) -> bool:
        """Whether `run.reuse` may stand in for the start version's unseen scoring: the wiring matched it on the whole key
        (pin, dataset version, tree, R, eval model); the parts the runner can see are checked again here, and the stored
        items must be a whole scoring of this loop's unseen items. Anything else: scored afresh, as before BR."""
        run = self.s["run"]
        reuse = run["reuse"]
        if reuse is None:
            return False
        return reuse["tree_hash"] == start["tree_hash"] and reuse["repeats"] == run["repeats"] \
            and reuse["pin_hash"] == run["pin_hash"] and reuse["eval_model"] == self.spec.eval_model \
            and len(reuse["items"]) == self.spec.splits["holdout"] and set(reuse["passes"]) == set(reuse["items"])

    def _reuse_data_check(self, file: EvalFile) -> None:
        """5.2 BR review 1: the launch matched the dataset version the repo's record knew, but the data can change with
        no re-pin and is only seen when an eval reports it. A setup eval (practice or check items) that reports another
        version than the stored scores were made on drops the reuse (fix round 2: an eval that reports no version says
        nothing about the data, so it keeps the reuse). Fix round 3: only in the setup (the reuse serves only there)."""
        reuse = self.s["run"]["reuse"]
        if reuse is None or self.s["reused"] or self.s["phase"] != "setup" or file.dataset is None:
            return
        from core.agents import lineage  # (lazy: lineage imports this module)
        if lineage.dataset_hash(reuse["pin_hash"], file.dataset.version) == reuse["dataset"]:
            return
        self._drop_reuse("The data changed since the stored unseen scores were made", reason="data_changed")

    def _drop_reuse(self, why: str, reason: str) -> None:
        """BR fix round 2: a reuse the launch counted on is gone (the data changed, or the runner's own check of the stored
        scores failed). The setup then scores the start version afresh, but the launch's room was counted for one try's
        looks only: when the setup's and one try's looks no longer fit under the cap, the run stops here, before any
        unseen look, and says to prepare the launch again (no setup whose try could never be scored)."""
        self.s["run"]["reuse"] = None
        need = 2 * self._units("holdout")
        if loop_gates.unseen_room(self.unseen_looks(), need, self.unseen_cap()):
            self._feed(f"{why}: the setup scores the start version on {self._label('holdout')} afresh", reason=reason)
            return
        self._feed(f"{why}: scoring the start version afresh and one try would need {need} looks on "
                   f"{self._label('holdout')}, more than are left. Prepare the launch again", reason=reason,
                   looks=self.unseen_looks(), cap=self.unseen_cap())
        self._stop("unseen_used_up", need=f"the setup and one try need {need}")

    def _reuse_words(self) -> str | None:
        """Where the reused scores came from, for a Details row ("reused from run 3"); None when nothing was reused."""
        reuse = self.s["run"]["reuse"]
        if not self.s["reused"] or reuse is None:
            return None
        return f"reused from run {reuse['run']}" if reuse["run"] is not None else "reused from an earlier run"

    def _reuse_setup(self, start: dict) -> bool:
        """Set the start version's unseen scores from `run.reuse`, exactly as a fresh scoring of R runs would have set
        them (the mean score, each item's mean, the first run's passes, the unseen stats), with no child and no look.
        False (score it afresh) when the stored scores do not fit."""
        if not self._reusable(start):
            if self.s["run"]["reuse"] is not None:  # fix round 2: a reuse the launch counted on does not fit
                self._drop_reuse("The stored unseen scores do not fit this run", reason="reuse_mismatch")
            return False
        reuse = self.s["run"]["reuse"]
        start["scores"]["holdout"] = float(reuse["score"])
        start["holdout_items"] = dict(reuse["items"])
        start["holdout_passes"] = dict(reuse["passes"])
        if start.get("stats") is not None:
            start["stats"]["holdout"] = copy.deepcopy(reuse["stats"])
        sim = start["sim"]
        if sim is not None and sim["at"]["look"] is None:  # 5.2 D2: in the order a fresh scoring's look takes
            self._stamp(sim, "look")
        self.s["reused"] = True
        where = self._reuse_words()[len("reused from "):]
        self._feed(f"Version {start['number']} was already scored on {self._label('holdout')} under this grader pin "
                   f"with the same data and settings, so its score from {where} is reused: "
                   f"{start['scores']['holdout']:.3f}{_runs_words(reuse['repeats'])}, no unseen looks",
                   version=start["number"], baseline=self._reuse_words())
        return True

    def _try_start(self, work: dict, slots: Slots) -> None:
        s = self.s
        if self._used_up(work):
            return
        if work["op"] == "pregates":
            work["started"] = True
            self._out.append(RunPreGates(work["key"], work["commit"], self._version(s["parent"])["commit"]))
            return
        # 5.2 D4: a free check is estimated at nothing (no model call): it runs before any paid step
        estimate = 0.0 if work.get("ceiling") is not None else self.estimate(self._kind(work), work["units"])
        if s["spent"] + self.reserved() + estimate > s["run"]["cost_cap_usd"]:
            self._stop("cost_cap", estimate=estimate)
            return
        if not slots(work["role"]):
            if not s["waiting"]:
                s["waiting"] = True
                self._feed("Waiting for a free run slot", key=work["key"])
            return
        s["waiting"] = False
        work["started"] = True
        work["estimate"] = estimate
        self._out.append(self._start_command(work))

    def _start_command(self, work: dict) -> StartChild:
        s = self.s
        if work["role"] == "propose":
            parent = self._version(s["parent"])
            info = {"number": parent["number"], "commit": parent["commit"],
                    "practice": parent["scores"]["train"], "check": parent["scores"]["dev"],
                    "artifact": parent["artifact"]}
            return StartChild(work["key"], "propose", None, parent["commit"], None, 1, s["iteration"], info)
        return StartChild(work["key"], "eval", work["version"], work["commit"], work["split"], work["units"],
                          s["iteration"], ceiling=work.get("ceiling"))

    def _plan_next(self) -> None:
        s = self.s
        if s["phase"] == "setup":
            start = self._version(s["run"]["start"]["number"])
            done = {c["check"] for c in s["ceilings"]}
            for index, name in enumerate(self.spec.ceiling_checks, 1):  # 5.2 D4: the free checks first, before any
                if index not in done:  # paid step (each once; a failed one is recorded and the setup goes on)
                    self._new_work("child", f"setup.free{index}", role="eval", split="dev", units=1,
                                   version=start["number"], commit=start["commit"], ceiling=name)
                    return
            for split in loops.SPLITS:
                if start["scores"][split] is None:
                    if split == "holdout" and self._reuse_setup(start):
                        continue  # 5.2 BR: the stored unseen scores stand in: no child, no look
                    if s["phase"] == "stopped":
                        return  # BR fix round 2: a dropped reuse left no room for the setup and a try
                    units = self._units(split, setup=True)
                    self._new_work("child", f"setup.{SPLIT_WORDS[split]}", role="eval", split=split, units=units,
                                   version=start["number"], commit=start["commit"])
                    return
            s["phase"] = "iterating"
            s["cost_mark"] = s["spent"]
            return
        if not s["in_iteration"]:
            if s["iteration"] >= s["run"]["iterations"]:
                self._stop("iterations")
                return
            if s["turndowns"] >= s["run"]["plateau"]:
                self._stop("plateau")
                return
            if not loop_gates.unseen_room(self.unseen_looks(), self._units("holdout"), self.unseen_cap()):
                self._stop("unseen_used_up")  # 5.2 FX1 review 2: no paid try whose pick could never be scored
                return
            card = self.pending_card()
            s["iteration"] += 1
            s["in_iteration"] = True
            s["picked"] = False
            s["winner"] = None
            s["candidates"] = []
            s["parent"] = card["version"] if card else s["active"]
            waiting = ", waiting for your OK" if card else ""
            self._feed(f"Try {s['iteration']} of {s['run']['iterations']}: building on version {s['parent']}{waiting}",
                       iteration=s["iteration"])
            return
        for cand in s["candidates"]:
            status = cand["status"]
            if status == "proposing":
                self._new_work("child", f"i{s['iteration']}.c{cand['index']}.propose", role="propose",
                               cand=cand["index"], commit=self._version(s["parent"])["commit"])
                return
            if status == "gating":
                self._new_work("pregates", f"i{s['iteration']}.c{cand['index']}.gates", cand=cand["index"],
                               commit=cand["commit"])
                return
            if status in ("eval_train", "eval_dev", "holdout"):
                split = {"eval_train": "train", "eval_dev": "dev", "holdout": "holdout"}[status]
                self._new_work("child", f"i{s['iteration']}.c{cand['index']}.{SPLIT_WORDS[split]}", role="eval", split=split,
                               units=self._units(split), cand=cand["index"], version=cand["number"], commit=cand["commit"])
                return
        if len(s["candidates"]) < s["run"]["best_of"]:
            s["candidates"].append({"index": len(s["candidates"]) + 1, "commit": None, "number": None, "cost": 0.0,
                                    "status": "proposing", "claimed": None})
            return
        if not s["picked"]:
            self._pick()
            return
        self._finish_iteration()

    # best of N (plan §6.3 steps 3 and 5)
    def _better(self, a: float, b: float) -> bool:
        return a > b if self.spec.direction == "max" else a < b

    def _pick(self) -> None:
        s = self.s
        s["picked"] = True
        scored = [c for c in s["candidates"] if c["status"] == "scored"]
        if not scored:
            return
        winner = scored[0]
        for cand in scored[1:]:  # ties keep the earlier candidate
            if self._better(self._version(cand["number"])["scores"]["dev"],
                            self._version(winner["number"])["scores"]["dev"]):
                winner = cand
        s["winner"] = winner["number"]
        for cand in scored:
            if cand is not winner:
                cand["status"] = "not_picked"
                version = self._version(cand["number"])
                version["status"] = "not_picked"
                result = GateResult("best_of", False, f"Not picked: version {winner['number']} did better on "
                                                      f"{self._label('dev')}")
                version["gate"] = _gate_record(result)
                _add_line(version, result)
                self._emit("harness.rejected", by="gate", gate="best_of", reason="not_picked",
                           version=cand["number"])
        if len(s["candidates"]) > 1:
            self._feed(f"Tried {len(s['candidates'])} versions at once; picked version {winner['number']}, the best "
                       f"on {self._label('dev')}", iteration=s["iteration"], version=winner["number"])
        parent = self._version(s["parent"])
        version = self._version(winner["number"])
        mine, theirs = version["scores"]["dev"], parent["scores"]["dev"]
        if theirs is None or not self._better(mine, theirs):
            self._turn_down(winner, GateResult("check_score", False, f"Not better than version {parent['number']} on "
                                                                     f"{self._label('dev')}"))
            return
        _add_line(version, GateResult("check_score", True, f"Better than version {parent['number']} on "
                                                           f"{self._label('dev')} ({mine:.3f} against {theirs:.3f})"))
        winner["status"] = "holdout"  # the only candidate of this try that will be scored on the unseen items

    def _outcome(self) -> str:
        s = self.s
        cands = s["candidates"]
        statuses = [c["status"] for c in cands]
        winner = next((c for c in cands if c["number"] is not None and c["number"] == s["winner"]), None)
        if winner is not None and winner["status"] == "carded":
            return "card"
        if winner is not None and winner["status"] == "crashed":
            return "crash"  # the chosen one crashed on the unseen items
        if "turned_down" in statuses:
            return "turned_down"
        if "crashed" in statuses:
            return "crash"
        return "skipped"

    def _kind_skipped(self) -> bool:
        """5.2 D2: whether this iteration's candidates include one the kind-repeat rule skipped (an exact repeat makes
        no version, so it never counts here)."""
        for c in self.s["candidates"]:
            v = self.s["versions"].get(str(c["number"])) if c["status"] == "skipped" and c["number"] is not None else None
            if v is not None and (v.get("gate") or {}).get("gate") == "repeat_kind":
                return True
        return False

    def _log_iteration(self, outcome: str) -> None:
        s = self.s
        s["iterations_log"].append({"iteration": s["iteration"], "outcome": outcome, "tried": len(s["candidates"]),
                                    "picked": s["winner"], "parent": s["parent"]})
        s["iterations_log"] = s["iterations_log"][-1000:]
        s["in_iteration"] = False

    def _finish_iteration(self) -> None:
        s = self.s
        outcome = self._outcome()
        self._log_iteration(outcome)
        if outcome == "card":
            s["turndowns"] = 0
            s["crashes"] = 0
        elif outcome == "turned_down":
            s["turndowns"] += 1
            s["crashes"] = 0
        elif outcome == "crash":
            self._count_crash()
        else:  # skipped: neither a turn-down nor a crash
            s["crashes"] = 0
            if self._kind_skipped():  # 5.2 D2 (planner): a kind skip counts toward the plateau, as a turn-down row
                s["turndowns"] += 1

    def _count_crash(self) -> None:
        self.s["crashes"] += 1
        if self.s["crashes"] >= MAX_CRASHES:
            self._stop("crashes")

    # turn-downs, crashes and cards
    def _turn_down(self, cand: dict, result: GateResult, detail: str | None = None) -> None:
        cand["status"] = "turned_down"
        version = self._version(cand["number"])
        version["status"] = "turned_down"
        version["gate"] = _gate_record(result)
        _add_line(version, result)
        code = reason_code(result)
        self._emit("harness.rejected", by="gate", gate=result.gate, reason=code, version=cand["number"])
        words = _lower_first(result.reason)
        if code == "within_noise" and "improvement" in result.numbers and "bar" in result.numbers:
            # C5b (C6's second review): a gain inside the noise must not read like a win
            words = f"only +{result.numbers['improvement']:.3f}, within the noise ({result.numbers['bar']:.3f})"
        # U-9: an automatic rejection says so ("turned down" is the user's own word, in _on_decision)
        extra = {"slice": int(result.numbers["slice"])} if "slice" in result.numbers else {}  # 5.2 D5 (an index)
        self._feed(f"Version {cand['number']} rejected by the rules: {words}", version=cand["number"],
                   gate=result.gate, reason=code, detail=detail, commit=cand["commit"], **extra)

    def _crash_words(self, role: str, why: str) -> str:
        who = "the writer" if role == "propose" else "the grader"  # U-5: the setup's words
        return {"error": f"{who} stopped with an error", "no_file": f"{who} wrote no valid result",
                "no_snapshot": f"{who} left no new version", "lost": f"{who} was lost in a restart twice",
                "bad_result": f"{who} wrote a result of the wrong shape",
                "limit": f"{who} ran past its time limit and was ended"}[why]  # 5.2 FX1 (D9 chaos F4)

    def _crash_work(self, work: dict, why: str) -> None:
        s = self.s
        if work.get("ceiling") is not None:  # 5.2 D4: a free check lost twice in restarts: failed, never a crash
            self._ceiling_done(work, "failed")
            return
        s["work"] = None
        words = self._crash_words(work["role"], why)
        if work["cand"] is None:  # a setup step: retried while the crash streak allows
            self._feed(f"Setting up crashed: {words}", key=work["key"], split=SPLIT_WORDS[work["split"]])
            self._count_crash()
            return
        cand = s["candidates"][work["cand"] - 1]
        cand["status"] = "crashed"
        if cand["number"] is not None:
            self._version(cand["number"])["status"] = "crashed"
            self._feed(f"Version {cand['number']} crashed: {words}", version=cand["number"], key=work["key"])
        else:
            self._feed(f"A proposal crashed: {words}", key=work["key"], iteration=s["iteration"])

    def _on_lost(self, work: dict) -> None:
        """A child not alive after a restart: kill it by its old key and launch id (it may still run: a re-run must not
        run beside it, review M3 a), charge its estimate as spent (review M2), and keep it so a late end's cost above
        that charge still counts; then re-run it once, or count a crash."""
        self._out.append(KillChild(work["key"], work["launch_id"]))
        self._record_cost(work["key"], self._kind(work), work["units"], work["estimate"], work["estimate"],
                          self.s["iteration"])
        self._remember(work, 0.0, work["estimate"])
        if work["lost"] >= MAX_LOST_RERUNS:
            self._crash_work(work, "lost")
            return
        lost = work["lost"] + 1
        label = work["key"].split(".", 1)[1]
        self.s["seq"] += 1
        work.update({"key": f"w{self.s['seq']}.{label}", "launch_id": None, "lost": lost, "started": False,
                     "estimate": 0.0, "held": False})
        who = "a proposal" if work["role"] == "propose" else "a check"
        self._feed(f"Running {who} again: it was lost in a restart", key=work["key"])

    def _kill(self, work: dict | None) -> None:
        """Kill the live child (C5b kills by pid tree); its cost still counts when it comes, and its estimate is held
        back from the cap until then. An eval never confirmed started counts its look (it may have run)."""
        s = self.s
        if work is None or work["op"] != "child" or not work["started"]:
            return
        if work["role"] == "eval" and work["launch_id"] is None:
            self._look(work)
        self._out.append(KillChild(work["key"], work["launch_id"]))
        self._remember(work, work["estimate"], 0.0)

    def _remember(self, work: dict, estimate: float, charged: float) -> None:
        """Keep a child whose end may still come: its cost counts when it does (less what was `charged` already);
        `estimate` is held back from the cap until then."""
        s = self.s
        s["killed"] = (s["killed"] + [{"key": work["key"], "kind": self._kind(work), "units": work["units"],
                                       "estimate": estimate, "iteration": s["iteration"],
                                       "launch_id": work["launch_id"], "charged": charged}])[-100:]

    # the stop (plan §6.5)
    def _stop(self, reason: str, estimate: float | None = None, need: str | None = None) -> None:
        s = self.s
        need = need or self._unseen_need()  # (read before the phase changes; BR fix round 2 may name its own)
        work = s["work"]
        self._kill(work)
        if s["in_iteration"] and s["picked"] and work is None and all(
                c["status"] in TERMINAL for c in s["candidates"]):
            self._log_iteration(self._outcome())  # the try had finished: log it (the streaks no longer matter)
        s["work"] = None
        s["waiting"] = False
        s["phase"] = "stopped"
        s["stop_reason"] = reason
        # E-7: a wall clock set back since the start must not make a stop "before the start" (that record would not load)
        s["stopped_at"] = max(self._now, s["run"]["started_at"])
        run = s["run"]
        text = {
            "iterations": f"Stopped: {run['iterations']} tries done",
            "plateau": f"Stopped: {s['turndowns']} versions in a row were rejected by the rules",
            "cost_cap": f"Stopped: the next step would pass the cost cap ({_money(s['spent'])} spent of "
                        f"{_money(run['cost_cap_usd'])})",
            "wall": f"Stopped: the loop's time limit ({_hours(run['loop_wall_s'])}) was reached",
            "user": "Stopped by you",
            "crashes": f"Stopped: {MAX_CRASHES} crashes in a row",
            # FX1 fix round (E2): "used up" only at 0 left, else how many are left and what the next scoring needs
            "unseen_used_up": "Stopped: " + _lower_first(loop_gates.unseen_words(self.unseen_looks(), self.unseen_cap(),
                                                                                need, self.spec.item_noun_plural)),
        }[reason]
        self._emit("loop.stopped", reason=reason)
        self._feed(text, reason=reason, estimate=None if estimate is None else round(estimate, 4))
        if reason == "crashes" and not s["alert_raised"]:
            s["alert_raised"] = True
            self._out.append(RaiseAlert(f"Loop {self.spec.name} stopped after {MAX_CRASHES} crashes in a row",
                                        {"run_id": run["run_id"], "reason": "crashes"}))

    # event handlers
    def _current(self, key: str, op: str = "child") -> dict | None:
        work = self.s["work"]
        if self.s["phase"] == "stopped" or work is None or work["key"] != key or work["op"] != op \
                or not work["started"]:
            return None
        return work

    def _on_started(self, event: ChildStarted) -> None:
        if not isinstance(event.launch_id, str) or not LAUNCH_ID_RX.fullmatch(event.launch_id):
            raise RunnerError("The launch id is not of the right shape.")
        work = self._current(event.key)
        if work is None or work["launch_id"] is not None:
            return
        work["launch_id"] = event.launch_id
        if work["role"] == "eval":
            self._look(work)

    def _look(self, work: dict) -> None:
        """Every scoring is a look at its split, counted when it starts (a lost and re-run one counts twice). RG: each of
        the R runs on the unseen items is a look (the K setup re-runs on the check items stay one look, as before).
        5.2 D4: a free check is no look: it scores a fixed predictor the grader holds, never a version's rules."""
        if work.get("ceiling") is not None:
            return
        looks = work["units"] if work["split"] == "holdout" else 1
        self.s["looks"][self.s["run"]["pin_hash"]][work["split"]] += looks
        if work["split"] == "holdout" and work["version"] is not None:  # 5.2 D2: the version's first unseen look
            sim = self._version(work["version"])["sim"]
            if sim is not None and sim["at"]["look"] is None:
                self._stamp(sim, "look")

    def _stamp(self, sim: dict, what: str) -> None:
        """5.2 D2: `what` (SIM_FIELDS) of a version was decided now: the next value of the run's SIM counter."""
        self.s["sim_clock"] += 1
        sim["at"][what] = self.s["sim_clock"]

    def _on_refused(self, event: ChildRefused) -> None:
        work = self._current(event.key)
        if work is None or work["launch_id"] is not None:
            return
        work.update({"started": False, "held": True, "estimate": 0.0})
        self.s["waiting"] = True  # a started child is never waiting, so this is always a new wait
        if event.unsaved:
            self._feed(UNSAVED_WAIT, key=work["key"], reason="unsaved")
        else:
            self._feed("Waiting for a free run slot", key=work["key"])

    def _record_cost(self, key: str, kind: str, units: int, estimate: float, actual: float, iteration: int,
                     sample: bool = False) -> None:
        s = self.s
        s["costs"].append({"key": key, "kind": kind, "units": units, "estimate": estimate, "actual": actual,
                           "iteration": iteration, "sample": bool(sample and actual > 0)})
        s["spent"] += actual

    def _late_cost(self, key: str, actual: float) -> bool:
        """The cost of a child killed (at a stop, a rejection or a loss) still counts, less what was charged for it.
        Two entries can share a key (a same-key re-send, then a kill): the end releases the one holding the most back,
        and the other stays for a second end."""
        matches = [i for i, entry in enumerate(self.s["killed"]) if entry["key"] == key]
        if not matches:
            return False
        i = max(matches, key=lambda j: self.s["killed"][j]["estimate"])
        entry = self.s["killed"].pop(i)
        if actual is None:  # C5b M-b: an unknown cost charges what was held back for it
            actual = entry["charged"] + entry["estimate"]
        self._record_cost(key, entry["kind"], entry["units"], entry["estimate"], max(0.0, actual - entry["charged"]),
                          entry["iteration"])
        return True

    def _take_cost(self, work: dict, actual: float | None, sample: bool) -> None:
        if actual is None:  # C5b M-b: an unknown cost charges the step's estimate (never a sample)
            actual, sample = float(work["estimate"]), False
        self._record_cost(work["key"], self._kind(work), work["units"], work["estimate"], actual, self.s["iteration"],
                          sample)
        if work["cand"] is not None:
            cand = self.s["candidates"][work["cand"] - 1]
            cand["cost"] += actual
            if cand["number"] is not None:
                self._version(cand["number"])["cost"] += actual

    def _on_proposer_ended(self, event: ProposerEnded) -> None:
        if (event.cost_usd is not None and not _finite(event.cost_usd, 0, 1000)) or type(event.ok) is not bool:
            raise RunnerError("The proposer's result is not of the right shape.")
        cost = None if event.cost_usd is None else float(event.cost_usd)
        work = self._current(event.key)
        if work is None or work["role"] != "propose":
            self._late_cost(event.key, cost)
            return
        good = event.ok and isinstance(event.commit, str) and bool(COMMIT_RX.fullmatch(event.commit))
        self._take_cost(work, cost, good)
        if not event.ok:
            self._crash_work(work, "error")
            return
        if not isinstance(event.commit, str) or not COMMIT_RX.fullmatch(event.commit):
            self._crash_work(work, "no_snapshot")
            return
        cand = self.s["candidates"][work["cand"] - 1]
        cand["commit"] = event.commit
        cand["status"] = "gating"
        # 5.2 D2: enums only; anything else (free text, None, another type) is "not given"
        cand["claimed"] = event.claimed if isinstance(event.claimed, str) and event.claimed in loop_gates.CLAIMED_KINDS \
            else loop_gates.NOT_GIVEN
        self.s["work"] = None

    def _on_eval_ended(self, event: EvalEnded) -> None:
        if event.outcome not in EVAL_OUTCOMES or (event.cost_usd is not None and not _finite(event.cost_usd, 0, 1000)) \
                or (event.outcome == "ok") != isinstance(event.eval_file, EvalFile):
            raise RunnerError("The eval's result is not of the right shape.")
        file = event.eval_file
        cost = float(file.cost_usd) if file is not None else None if event.cost_usd is None else float(event.cost_usd)
        work = self._current(event.key)
        if work is None or work["role"] != "eval":
            self._late_cost(event.key, cost)
            return
        if work["launch_id"] is None:  # it ended before its start was confirmed: its look still counts, once
            self._look(work)
        free = work.get("ceiling") is not None
        self._take_cost(work, cost, event.outcome == "ok" and not free)  # (a free check's cost is never a sample)
        if free:
            self._ceiling_ended(work, event.outcome, file)
            return
        if event.outcome in ("error", "no_file", "limit"):
            self._crash_work(work, event.outcome)
            return
        if event.outcome in ("harness_refused", "grader_refused"):
            if work["cand"] is None:
                self._crash_work(work, "error")  # the start version's own export: not a candidate's turn-down
                return
            self.s["work"] = None
            result = _harness_refused(event.message) if event.outcome == "harness_refused" \
                else _grader_refused(event.message)
            self._turn_down(self.s["candidates"][work["cand"] - 1], result, detail=event.message[:300] or None)
            return
        if file.split != work["split"] or len(file.runs) != work["units"] \
                or any(self.spec.primary not in run.metrics for run in file.runs):
            self._crash_work(work, "bad_result")
            return
        if work["cand"] is None:
            self._setup_scored(work, file)
        else:
            self._candidate_scored(work, file)

    def _ceiling_ended(self, work: dict, outcome: str, file: EvalFile | None) -> None:
        """5.2 D4: a free check ended. Scored and free (the grader's file names no model call and no cost): ok, with its
        check-item numbers. A file that names a model call or a cost: not_free (not used: the line would not be a free
        ceiling). Anything else: failed. Never a crash and never a stop: the setup goes on to the paid steps."""
        if outcome != "ok" or file is None or file.split != "dev" or len(file.runs) != 1 \
                or self.spec.primary not in file.runs[0].metrics:
            self._ceiling_done(work, "failed")
            return
        if file.model_calls != 0 or file.cost_usd != 0:
            self._ceiling_done(work, "not_free")
            return
        self._ceiling_done(work, "ok", statistics.fmean(file.values(self.spec.primary)),
                           statistics.fmean(file.item_means()))

    def _ceiling_done(self, work: dict, status: str, score: float | None = None, item_mean: float | None = None) -> None:
        s = self.s
        s["work"] = None
        index = self.spec.ceiling_checks.index(work["ceiling"]) + 1
        s["ceilings"] = [c for c in s["ceilings"] if c["check"] != index] + [
            {"check": index, "status": status, "score": score, "item_mean": item_mean}]
        of = f"Free check {index} of {len(self.spec.ceiling_checks)}"  # (never its name: privacy, plan §11)
        if status == "ok":
            self._feed(f"{of} scored {score:.3f} on {self._label('dev')} (no AI, no cost)", check=index)
        elif status == "not_free":
            self._feed(f"{of} was not used: its result named a model call or a cost", check=index)
        else:
            self._feed(f"{of} gave no result; the setup goes on without it", check=index)

    def _setup_scored(self, work: dict, file: EvalFile) -> None:
        s = self.s
        s["work"] = None
        s["crashes"] = 0
        version = self._version(work["version"])
        split = work["split"]
        values = file.values(self.spec.primary)
        version["scores"][split] = statistics.fmean(values)
        self._sim_scored(version, file, None)
        self._stats_scored(version, file)
        if split == "train":
            version["artifact"] = file.artifact
            self._feed(f"Scored version {version['number']} on {self._label('train')}: {values[0]:.3f}",
                       version=version["number"])
        elif split == "dev":
            s["noise"] = {"dev_means": file.item_means(), "dev_passes": [file.item_passes(i)
                                                                         for i in range(len(file.runs))],
                          "dev_slices": [dict(run.slices) for run in file.runs]}  # 5.2 D5
            self._feed(f"Measured the noise: version {version['number']} scored {len(values)} times on "
                       f"{self._label('dev')} (average {version['scores']['dev']:.3f})", version=version["number"])
        else:
            version["holdout_items"] = file.item_averages()  # RG: each item's mean over the R runs
            version["holdout_passes"] = file.item_passes()  # the first run's passes: the item check's flip rate is per run
            self._feed(f"Scored version {version['number']} on {self._label('holdout')}: "
                       f"{version['scores']['holdout']:.3f}{_runs_words(len(values))}", version=version["number"])
        self._reuse_data_check(file)  # 5.2 BR review 1 (fix round 2: last, after the score's own line)

    def _candidate_scored(self, work: dict, file: EvalFile) -> None:
        s = self.s
        s["work"] = None
        cand = s["candidates"][work["cand"] - 1]
        version = self._version(cand["number"])
        split = work["split"]
        value = statistics.fmean(file.values(self.spec.primary))  # RG: the mean of the R runs on the unseen items
        version["scores"][split] = value
        parent = s["versions"].get(str(version["parent"])) if version["parent"] is not None else None
        self._sim_scored(version, file, parent)
        self._stats_scored(version, file)
        hard = loop_gates.gate_hard_checks(run.checks for run in file.runs)
        if split == "train":
            version["artifact"] = file.artifact
        if split == "holdout":
            version["holdout_items"] = file.item_averages()
            version["holdout_passes"] = file.item_passes()
        line = f"Version {cand['number']} scored {value:.3f} on {self._label(split)}{_runs_words(len(file.runs))}"
        details = {"version": cand["number"], "split": SPLIT_WORDS[split]}
        if split != "holdout":
            self._feed(line, **details)
        elif not hard.passed:  # U-8: an unseen score always says how it was judged
            self._feed(f"{line}: not judged", **details)
        if not hard.passed:
            self._turn_down(cand, hard)
            return
        _add_line(version, GateResult("hard_checks", True, f"Every check passed on {self._label(split)}"))
        if split == "train":
            kind = self._repeat_kind(version)
            if kind is not None and kind.skipped:
                self._skip_kind(cand, kind)
                return
            if kind is not None:
                _add_line(version, kind)
            cand["status"] = "eval_dev"
        elif split == "dev":
            cand["status"] = "scored"
        else:
            self._judge(cand, line, details)

    # 5.2 D2: the typed self-improvement record
    def _sim_scored(self, version: dict, file: EvalFile, parent: dict | None) -> None:
        """What a scoring adds to the version's SIM record: on the practice items its slices and (a candidate) its target
        slices against its parent's, from practice results only; on the check items its mean item score, its run count
        and (a candidate) better, worse or within the noise against its parent. Unseen scorings add nothing here."""
        sim = version["sim"]
        if sim is None:
            return
        psim = parent["sim"] if parent is not None else None
        if file.split == "train":
            sim["practice_slices"] = _slice_means(file)
            if parent is not None:
                sim["targets"] = loop_gates.target_slices(sim["practice_slices"],
                                                          psim["practice_slices"] if psim else None, self.spec.direction)
            self._stamp(sim, "train")
        elif file.split == "dev":
            sim["check_mean"] = statistics.fmean(file.item_means())
            sim["check_runs"] = len(file.runs)
            noise = self.s["noise"]
            if parent is not None and psim is not None and psim["check_mean"] is not None and noise is not None:
                sim["check_label"] = loop_gates.check_label(
                    sim["check_mean"], psim["check_mean"], psim["check_runs"] or 1, noise["dev_means"],
                    margin=self.spec.budgets["fixed_margin"], direction=self.spec.direction)
            self._stamp(sim, "dev")

    # 5.2 D5: declared slices, their item counts and the cost per run, per split
    def _stats_scored(self, version: dict, file: EvalFile) -> None:
        """What a scoring adds to the version's per-split numbers (its declared slices' means over the runs, their item
        counts from the first run when the grader gives them, its cost per run), and the undeclared slices the file
        reported (already dropped by the reader: only their count is seen, once per scoring, in the feed)."""
        if file.undeclared:
            seen = self.s.get("slices_ignored", 0)
            self.s["slices_ignored"] = max(seen, file.undeclared)
            if file.undeclared > seen:  # D5 review nit: said when the count first reaches a new high, not every scoring
                self._feed(f"{file.undeclared} undeclared slice{'s' if file.undeclared != 1 else ''} ignored when "
                           f"version {version['number']} was scored on {self._label(file.split)}",
                           version=version["number"], ignored=file.undeclared)
        if version.get("stats") is None:
            return
        counts = file.runs[0].slice_items if file.runs else None
        version["stats"][file.split] = {"slices": _slice_means(file), "items": dict(counts) if counts is not None
                                        else None, "run_cost": float(file.cost_usd) / max(1, len(file.runs))}

    def _run_cost(self, version: dict) -> float | None:
        """Cost per run on the unseen items: the one scoring both versions get alike (R runs of the same items; on the
        check items the setup ran K re-runs, a candidate R)."""
        stats = (version.get("stats") or {}).get("holdout")
        return stats["run_cost"] if stats is not None else None

    def _richer_gates(self, version: dict, active: dict, nf: GateResult) -> GateResult | None:
        """5.2 D5 (plan §8): the cost and quality rule, then the slice guard (a loop that declares slices only), after the
        noise floor, the paired gate and the item check and before the card, on the same eval files. Both compare with
        the version the unseen gates judged against (the active one). The first that fails is returned (None: both
        passed, their lines added)."""
        cost = loop_gates.gate_cost_quality(self._run_cost(version), self._run_cost(active),
                                            improvement=nf.numbers["improvement"], sigma=nf.numbers["sigma"],
                                            margin=self.spec.budgets["fixed_margin"], share=self.spec.cost_share)
        if not cost.passed:
            return cost
        _add_line(version, cost)
        names = self.spec.slices
        if names is None:
            return None
        mine = (version.get("stats") or {}).get("holdout")
        theirs = (active.get("stats") or {}).get("holdout")
        noise = self.s["noise"]
        guard = loop_gates.gate_slice_guard(mine["slices"] if mine else {}, theirs["slices"] if theirs else {},
                                            loop_gates.slice_sigmas((noise or {}).get("dev_slices") or [], names),
                                            names=names,
                                            margin=self.spec.slice_margin, direction=self.spec.direction,
                                            items=mine["items"] if mine else None,
                                            scale=loop_gates.slice_scale(self.spec.splits["dev"],
                                                                         self.spec.splits["holdout"], self.s["run"]["repeats"]))
        if not guard.passed:
            return guard
        _add_line(version, guard)
        return None

    def _repeat_kind(self, version: dict) -> GateResult | None:
        """The new skip rule's verdict for a candidate just scored on the practice items, against every other version of
        this run; None when it can't apply (no SIM record, no derived kind or no target slice)."""
        sim = version["sim"]
        if sim is None or sim["derived"] is None or not sim["targets"]:
            return None
        history = [(v["sim"]["derived"], v["sim"]["targets"] or [], v["sim"]["check_label"])
                   for v in self.s["versions"].values() if v["number"] != version["number"] and v["sim"] is not None]
        return loop_gates.gate_repeat_kind(sim["derived"], sim["targets"], history, check_words=self._label("dev"))

    def _skip_kind(self, cand: dict, result: GateResult) -> None:
        """Skipped by the new rule: not scored on the check items and not a turn-down (the try counts as skipped, as a
        repeat does); the version keeps its practice score and the gate's own words."""
        cand["status"] = "skipped"
        version = self._version(cand["number"])
        version["status"] = "turned_down"
        version["gate"] = _gate_record(result)
        _add_line(version, result)
        code = reason_code(result)
        self._emit("harness.rejected", by="gate", gate=result.gate, reason=code, version=cand["number"])
        words = result.reason.split(": ", 1)[1] if ": " in result.reason else result.reason
        self._feed(f"Version {cand['number']} skipped: {words}", version=cand["number"], gate=result.gate, reason=code,
                   commit=cand["commit"])

    def _judged_words(self, version: dict) -> str:
        """U-8: an unseen score's label against the active version, from the noise floor's judgement."""
        judgement = version["judgement"]
        if judgement is None:
            return "not judged"
        against = judgement["against"]
        return {"better": f"better than version {against}, beyond the noise",
                "worse": f"worse than version {against}, beyond the noise",
                "within_noise": f"within the noise of version {against}"}[judgement["label"]]

    def _judge(self, cand: dict, line: str, details: dict) -> None:
        """Noise floor, the paired gate (RG: only with repeats > 1) and the item check, against the ACTIVE version's
        unseen scores (plan §6.3 step 6, §6.4)."""
        s = self.s
        version = self._version(cand["number"])
        active = self._version(s["active"])
        noise = s["noise"]
        repeats = s["run"]["repeats"]
        nf = loop_gates.gate_noise_floor(active["holdout_items"] or {}, version["holdout_items"] or {},
                                    noise["dev_means"], dev_items=self.spec.splits["dev"],
                                    margin=self.spec.budgets["fixed_margin"], direction=self.spec.direction,
                                    repeats=repeats)
        if "bar" in nf.numbers:
            improvement, bar = nf.numbers["improvement"], nf.numbers["bar"]
            label = loop_gates.noise_label(improvement, bar)  # 5.2 D5: one rule (A/B's answer uses it too)
            version["judgement"] = {"improvement": improvement, "bar": bar, "label": label, "against": active["number"]}
            s["last_bar"] = bar
        self._feed(f"{line}: {self._judged_words(version)}", **details)
        if not nf.passed:
            self._turn_down(cand, nf)
            return
        _add_line(version, nf)
        # RG: paired runs only after the noise floor passed (its own turn-down already explains a fail), so the
        # paired gate's "within the noise" reason is for direct callers; keep this order.
        if repeats > 1:
            paired = loop_gates.gate_paired(active["holdout_items"] or {}, version["holdout_items"] or {},
                                       noise_floor_passed=nf.passed, direction=self.spec.direction,
                                       noun=self.spec.item_noun, noun_plural=self.spec.item_noun_plural)
            if not paired.passed:
                self._turn_down(cand, paired)
                return
            _add_line(version, paired)
        if self.spec.rung in loop_gates.ITEM_CHECK_RUNGS:
            ic = loop_gates.gate_item_check(active["holdout_passes"] or {}, version["holdout_passes"] or {},
                                       noise["dev_passes"], noun=self.spec.item_noun,
                                       noun_plural=self.spec.item_noun_plural)
            if not ic.passed:
                self._turn_down(cand, ic)
                return
            _add_line(version, ic)
        richer = self._richer_gates(version, active, nf)  # 5.2 D5: after the noise floor, before the card
        if richer is not None:
            self._turn_down(cand, richer)
            return
        self._card(cand)

    def _card(self, cand: dict) -> None:
        s = self.s
        version = self._version(cand["number"])
        judgement = version["judgement"]
        old = self.pending_card()
        card_id = f"{s['run']['run_id']}:card{len(s['cards']) + 1}"
        card = {"id": card_id, "version": cand["number"], "parent": version["parent"], "against": s["active"],
                "improvement": judgement["improvement"], "bar": judgement["bar"],
                "items": len(version["holdout_items"] or {}),
                "looks": s["looks"][s["run"]["pin_hash"]]["holdout"] + s["run"]["prior_looks"]["holdout"],
                "cost": s["spent"] - s["cost_mark"], "gates": [dict(line) for line in version["lines"]],
                "replaces": old["id"] if old else None, "status": "pending"}
        s["cost_mark"] = s["spent"]
        if old is not None:
            old["status"] = "superseded"
            self._version(old["version"])["status"] = "superseded"
            self._out.append(SupersedeCard(old["id"], card_id))
        s["cards"].append(card)
        cand["status"] = "carded"
        version["status"] = "carded"
        self._out.append(RecordCard(dict(card)))
        # 5.2 BR: judged against the start version's reused unseen scores: the card's feed line says so in its Details
        baseline = self._reuse_words() if card["against"] == s["run"]["start"]["number"] else None
        if old is not None:
            # E-8: the unseen gates compared it with the ACTIVE version only, not with the card it replaces
            self._feed(f"Version {cand['number']} is better than the active version {s['active']} beyond the noise "
                       f"(+{card['improvement']:.3f}; the bar was {card['bar']:.3f}) and builds on {version['parent']}; "
                       f"approve {cand['number']} instead?", version=cand["number"], card=card_id, replaces=old["id"],
                       baseline=baseline)
        else:
            self._feed(f"Version {cand['number']} beat version {s['active']} on {card['items']} "
                       f"{self._label('holdout')} by more than the noise (+{card['improvement']:.3f}; the bar was "
                       f"{card['bar']:.3f}): waiting for your OK", version=cand["number"], card=card_id,
                       baseline=baseline)

    def _on_facts(self, event: PreGateFacts) -> None:
        work = self._current(event.key, op="pregates")
        if work is None:
            return
        s = self.s
        error = event.export_error
        if error is not None and (not isinstance(error, tuple) or len(error) != 2
                                  or error[0] not in ("grader", "harness") or not isinstance(error[1], str)):
            raise RunnerError("The export error is not (grader|harness, message).")
        if error is None and (not isinstance(event.tree_hash, str) or not SHA256_RX.fullmatch(event.tree_hash)):
            raise RunnerError("The pre-gate facts have no tree hash.")
        if event.shape is not None and not _shape_ok(event.shape):
            raise RunnerError("The pre-gate facts' edit counts are not of the right shape.")
        # plan §7 order: scope, tamper, repeat, budget, rung; the first failure turns the candidate down
        results = [_harness_refused(error[1]) if error is not None and error[0] == "harness"
                   else loop_gates.gate_scope(event.changed_paths, new_modes=event.new_modes)]
        if results[-1].passed:
            if error is not None:  # the candidate's grader export was refused: tamper, with C4's reason
                results.append(_grader_refused(error[1]))
            else:
                results.append(loop_gates.gate_tamper(event.grader_hash, s["run"]["pin_hash"]))
        repeat = None
        if results[-1].passed:
            repeat = loop_gates.gate_repeat(event.tree_hash, s["seen"])
            if not repeat.skipped:
                results.append(repeat)
                results.append(loop_gates.gate_budget(event.line_counts, int(self.spec.budgets["max_file_lines"]),
                                                 int(self.spec.budgets["max_total_lines"]),
                                                 int(self.spec.budgets["max_files"]), rung=self.spec.rung))
                if results[-1].passed:
                    results.append(loop_gates.gate_rung(self.spec, event.name_status, event.numstat))
        cand = s["candidates"][work["cand"] - 1]
        s["work"] = None
        if repeat is not None and repeat.skipped:  # not a version: not numbered, not scored, not a turn-down
            cand["status"] = "skipped"
            self._feed(f"A proposal was the same as version {repeat.numbers['version']}: skipped",
                       iteration=s["iteration"], commit=cand["commit"], gate="repeat")
            return
        number = s["next_number"]
        s["next_number"] += 1
        cand["number"] = number
        tree_hash = event.tree_hash if error is None else None
        version = _new_version(number, cand["commit"], tree_hash, s["parent"], s["iteration"], "candidate")
        version["cost"] = cand["cost"]
        # 5.2 D2: the try's kind, both sides (the derived one from the edit's counts; none when they were not gathered)
        sim = version["sim"]
        sim["claimed"] = cand.get("claimed") or loop_gates.NOT_GIVEN
        self._stamp(sim, "claimed")
        if event.shape is not None:
            sim["shape"] = {k: int(event.shape[k]) for k in loop_gates.SHAPE_KEYS}
            sim["derived"] = loop_gates.derive_kind(sim["shape"])
            sim["mismatch"] = sim["claimed"] != loop_gates.NOT_GIVEN and sim["claimed"] != sim["derived"]
            self._stamp(sim, "derived")
        s["versions"][str(number)] = version
        if tree_hash is not None:
            s["seen"][tree_hash] = number
        self._emit("harness.proposed", version=number, commit=cand["commit"], tree_hash=tree_hash,
                   parent=s["parent"], iteration=s["iteration"])
        self._feed(f"Proposed version {number}", version=number, commit=cand["commit"], parent=s["parent"])
        failed = next((r for r in results if not r.passed), None)
        for result in results:
            if result is not failed:
                _add_line(version, result)
        if failed is not None:
            self._turn_down(cand, failed, detail=error[1][:300] if error is not None else None)
            return
        cand["status"] = "eval_train"

    def _on_decision(self, event: Decision) -> None:
        if type(event.approved) is not bool:
            raise RunnerError("The decision is not approve or turn down.")
        card = self.pending_card()
        if card is None or card["id"] != event.card_id:
            return  # a stale or unknown card: nothing moves
        s = self.s
        version = self._version(card["version"])
        if event.approved:
            card["status"] = "approved"
            version["status"] = "approved"
            s["active"] = card["version"]
            self._out.append(CloseCard(card["id"], "approved"))
            self._out.append(SetActive(version["number"], version["commit"], version["tree_hash"]))
            self._emit("harness.accepted", by="user", version=version["number"])
            # 5.2 D3: the run builds on it; going live is its own step (the loop page, with Windows Hello)
            self._feed(f"You approved version {version['number']}: the loop builds on it now (making it live is a "
                       f"separate step)",
                       version=version["number"], card=card["id"])
            return
        card["status"] = "rejected"
        version["status"] = "rejected"
        self._out.append(CloseCard(card["id"], "rejected"))
        self._emit("harness.rejected", by="user", gate="user", reason="turned_down", version=version["number"])
        self._feed(f"Version {version['number']} turned down by you; going on from version {s['active']}",
                   version=version["number"], card=card["id"])
        if s["phase"] != "stopped" and s["in_iteration"] and s["parent"] == version["number"]:
            self._drop_iteration()

    def _drop_iteration(self) -> None:
        """A rejection drops the pending candidate's descendants: this try was building on it (plan §6.4)."""
        s = self.s
        self._kill(s["work"])
        s["work"] = None
        s["waiting"] = False
        for cand in s["candidates"]:
            if cand["status"] not in ("turned_down", "skipped", "crashed", "not_picked"):
                cand["status"] = "dropped"
                if cand["number"] is not None:
                    self._version(cand["number"])["status"] = "dropped"
        s["iterations_log"].append({"iteration": s["iteration"], "outcome": "dropped",
                                    "tried": sum(1 for c in s["candidates"] if c["status"] != "skipped"),
                                    "picked": None, "parent": s["parent"]})
        s["iterations_log"] = s["iterations_log"][-1000:]
        s["in_iteration"] = False

    def _on_stop(self, _event: StopRequested) -> None:
        if self.s["phase"] != "stopped":
            self._stop("user")


def _runs_words(runs: int) -> str:
    return f" (average of {runs} runs)" if runs > 1 else ""


def _hours(seconds: int) -> str:
    return f"{seconds / 3600:g} h" if seconds % 360 == 0 else f"{seconds // 60} min"


def _words(message: str) -> str:
    """C4's plain-words refusal as a clause: "The grader holds a link." -> "the grader holds a link"."""
    return (_lower_first(str(message).strip().rstrip(".")) or "the export was refused")[:200]


def _harness_refused(message: str) -> GateResult:
    return GateResult("scope", False, f"Could not read the version's harness/ ({_words(message)})")


def _grader_refused(message: str) -> GateResult:
    return GateResult("tamper", False, f"Grader files changed ({_words(message)})")


def _add_line(version: dict, result: GateResult) -> None:
    version["lines"] = (version["lines"] + [_gate_record(result)])[-20:]


def _gate_record(result: GateResult) -> dict:
    """A gate's verdict as saved: its reason, the fixed label and (5.2 D1) its numbers (finite numbers under short
    snake_case keys only, at most MAX_GATE_NUMBERS; None when it gave none), which the lineage store keeps."""
    numbers = {k: v for k, v in dict(result.numbers or {}).items()
               if isinstance(k, str) and GATE_NUMBER_KEY_RX.fullmatch(k) and _finite(v, -1e15, 1e15)}
    return {"gate": result.gate, "passed": result.passed, "reason": result.reason,
            "code": "passed" if result.passed else reason_code(result),
            "numbers": dict(list(numbers.items())[:MAX_GATE_NUMBERS]) or None}


def _elapsed_default(state) -> None:
    """5.2 D8 (E-7): a record saved before D8 has no elapsed sum. It loads with the wall-clock span it had reached (its
    stop, else its last feed line, minus its start), within 0 and its limit: the best record there is, read once (from
    then on only the time it runs counts)."""
    if not isinstance(state, dict) or "elapsed_s" in state or not isinstance(state.get("run"), dict):
        return
    start, limit = state["run"].get("started_at"), state["run"].get("loop_wall_s")
    feed = state.get("feed") if isinstance(state.get("feed"), list) else []
    last = state.get("stopped_at")
    if last is None and feed and isinstance(feed[-1], dict):
        last = feed[-1].get("at")
    span = 0.0
    if _finite(start, -1e12, 1e12) and _finite(last, -1e12, 1e12) and _finite(limit, 0, 1e9):
        span = min(max(0.0, float(last) - float(start)), float(limit))
    state["elapsed_s"] = span


def _gate_numbers_default(state) -> None:
    """5.2 D1: a gate record saved before D1 has no numbers: it loads with None (nothing is guessed)."""
    if not isinstance(state, dict):
        return
    records = []
    for v in (state.get("versions") or {}).values() if isinstance(state.get("versions"), dict) else []:
        if isinstance(v, dict):
            records += [*(v.get("lines") or [] if isinstance(v.get("lines"), list) else []),
                        *([v["gate"]] if isinstance(v.get("gate"), dict) else [])]
    for c in state.get("cards") or [] if isinstance(state.get("cards"), list) else []:
        if isinstance(c, dict) and isinstance(c.get("gates"), list):
            records += c["gates"]
    for g in records:
        if isinstance(g, dict) and "numbers" not in g:
            g["numbers"] = None


def _new_version(number: int, commit: str, tree_hash: str | None, parent: int | None, iteration: int,
                 status: str) -> dict:
    return {"number": number, "commit": commit, "tree_hash": tree_hash, "parent": parent, "iteration": iteration,
            "status": status, "scores": {s: None for s in loops.SPLITS}, "holdout_items": None,
            "holdout_passes": None, "artifact": None, "judgement": None, "gate": None, "lines": [], "cost": 0.0,
            "sim": new_sim(), "stats": {s: None for s in loops.SPLITS}}


def new_sim() -> dict:
    """5.2 D2: an empty SIM record (every field not decided yet)."""
    return {"claimed": None, "derived": None, "mismatch": None, "shape": None, "practice_slices": None, "targets": None,
            "check_mean": None, "check_runs": None, "check_label": None, "at": {k: None for k in SIM_FIELDS}}


def _shape_ok(shape) -> bool:
    return isinstance(shape, Mapping) and set(shape) == set(loop_gates.SHAPE_KEYS) and all(
        type(v) is int and 0 <= v <= 10 ** 9 for v in shape.values())


def _slice_means(file: EvalFile) -> dict[str, float]:
    """5.2 D2: each slice the eval reported in every run, averaged over the runs (names as the grader gave them)."""
    names = set(file.runs[0].slices) if file.runs else set()
    for run in file.runs[1:]:
        names &= set(run.slices)
    return {name: statistics.fmean(run.slices[name] for run in file.runs) for name in sorted(names)}


def _sim_default(state) -> None:
    """5.2 D2: a record saved before D2 has no SIM records, no claimed kinds and no SIM counter: they load as None (a
    version) and 0 (the counter), so nothing is guessed. Its versions then never feed the skip rule, and the writer's
    frame shows their fields as 5.1 did."""
    if not isinstance(state, dict):
        return
    for v in (state.get("versions") or {}).values() if isinstance(state.get("versions"), dict) else []:
        if isinstance(v, dict) and "sim" not in v:
            v["sim"] = None
    for c in state.get("candidates") or [] if isinstance(state.get("candidates"), list) else []:
        if isinstance(c, dict) and "claimed" not in c:
            c["claimed"] = None
    if "sim_clock" not in state:
        state["sim_clock"] = 0


def _outer_default(state) -> None:
    """5.2 D4: a record saved before D4 has no free checks' results and its work no `ceiling`: none (nothing is
    guessed; its loop.json named none, as no collector before D4 knew the key)."""
    if not isinstance(state, dict):
        return
    if "ceilings" not in state:
        state["ceilings"] = []
    if isinstance(state.get("work"), dict) and "ceiling" not in state["work"]:
        state["work"]["ceiling"] = None


def _d5_default(state) -> None:
    """5.2 D5: a record saved before D5 has no per-split numbers (its versions load with None: never compared by the cost
    rule, never in the slice guard or the weakness view), no check re-runs' slices (none: every slice "not measured")
    and no undeclared count (0). Nothing is guessed."""
    if not isinstance(state, dict):
        return
    for v in (state.get("versions") or {}).values() if isinstance(state.get("versions"), dict) else []:
        if isinstance(v, dict) and "stats" not in v:
            v["stats"] = None
    if isinstance(state.get("noise"), dict) and "dev_slices" not in state["noise"]:
        state["noise"]["dev_slices"] = []
    if "slices_ignored" not in state:
        state["slices_ignored"] = 0


def _br_default(state) -> None:
    """5.2 BR: a record saved before BR has no stored unseen scores to reuse (its run's `reuse` is None) and its setup
    reused nothing (`reused` False): it loads unchanged otherwise."""
    if not isinstance(state, dict):
        return
    if isinstance(state.get("run"), dict) and "reuse" not in state["run"]:
        state["run"]["reuse"] = None
    if "reused" not in state:
        state["reused"] = False


def check_state(state) -> loops.LoopSpec:
    """The strict loader's checks: the schema, then the cross-references a restart relies on."""
    if not isinstance(state, dict) or state.get("format") != STATE_FORMAT:
        raise RunnerError("The loop run's saved state is not of a known format.")
    _conform(state, STATE_SCHEMA, "state")
    spec = _check_run(state["run"])
    versions = state["versions"]

    def need(ok: bool, what: str) -> None:
        if not ok:
            raise RunnerError(f"The loop run's saved state is not valid ({what}).")
    need(all(k == str(v["number"]) for k, v in versions.items()), "a version filed under another number")
    need(str(state["active"]) in versions and str(state["parent"]) in versions, "an unknown active or parent version")
    need(sum(1 for c in state["cards"] if c["status"] == "pending") <= 1, "more than one pending card")
    need(all(str(c["version"]) in versions for c in state["cards"]), "a card for an unknown version")
    need(len({c["id"] for c in state["cards"]}) == len(state["cards"]), "two cards with one id")
    need(state["run"]["pin_hash"] in state["looks"], "no look counts for the pin")
    need(all(n >= 0 for counts in state["looks"].values() for n in counts.values()), "a negative look count")
    need(len(state["candidates"]) <= state["run"]["best_of"], "more candidates than best_of")
    need(all(c["index"] == i + 1 for i, c in enumerate(state["candidates"])), "candidates out of order")
    need(all(c["number"] is None or str(c["number"]) in versions for c in state["candidates"]),
         "a candidate with an unknown version")
    need(all(c["units"] >= 1 for c in state["costs"]), "a cost with no run unit")
    need(state["spent"] >= 0 and state["seq"] >= 0 and state["iteration"] >= 0, "a negative count")
    need(max(int(k) for k in versions) < state["next_number"] <= MAX_VERSION + 1, "a version number in use or past 999,999")
    # money (review M1): every amount finite (the schema) and not negative; the card mark within what was spent
    run = state["run"]
    money = [state["spent"], state["cost_mark"], *(k["estimate"] for k in state["killed"]),
             *(k["charged"] for k in state["killed"]), *(c["actual"] for c in state["costs"]),
             *(c["estimate"] for c in state["costs"]), *(v["cost"] for v in versions.values()),
             *(c["cost"] for c in state["candidates"]), *(c["cost"] for c in state["cards"])]
    if state["work"] is not None:
        money.append(state["work"]["estimate"])
    need(all(m >= 0 for m in money), "a negative amount of money")
    need(state["cost_mark"] <= state["spent"] + 1e-9, "a card mark past what was spent")
    need(0 <= state["turndowns"] <= run["plateau"], "a turn-down row out of range")
    need(0 <= state["crashes"] < MAX_CRASHES or (state["crashes"] == MAX_CRASHES and state["stop_reason"] == "crashes"),
         "a crash row out of range")
    need(state["stopped_at"] is None or run["started_at"] <= state["stopped_at"], "a stop before the start")
    need(0 <= state["elapsed_s"] <= MAX_ELAPSED_S, "the time the loop ran is out of range")
    need(all(0 <= n <= MAX_LOOKS for counts in state["looks"].values() for n in counts.values()), "a look count out of range")
    # 5.2 D2: the SIM records' order stamps come from the run's counter, and the edit counts are not negative
    sims = [v["sim"] for v in versions.values() if v["sim"] is not None]
    need(state["sim_clock"] >= 0 and all(t is None or 1 <= t <= state["sim_clock"] for sim in sims
                                         for t in sim["at"].values()), "a SIM stamp out of step with its counter")
    need(all(sim["shape"] is None or _shape_ok(sim["shape"]) for sim in sims), "an edit count out of range")
    # labels (review L2): gate records name a known gate and a fixed reason; card ids are this run's; repeats name
    # versions this run knows
    records = [g for v in versions.values() for g in [*v["lines"], *([v["gate"]] if v["gate"] else [])]]
    records += [g for c in state["cards"] for g in c["gates"]]
    need(all(g["gate"] in GATE_NAMES and g["code"] in REASON_LABELS and (g["code"] == "passed") == g["passed"]
             for g in records), "a gate record with an unknown gate or reason")
    card_rx = re.compile(re.escape(run["run_id"]) + r":card[1-9][0-9]{0,5}")
    need(all(card_rx.fullmatch(c["id"]) for c in state["cards"]), "a card id of another shape")
    need(all(c["replaces"] is None or card_rx.fullmatch(c["replaces"]) for c in state["cards"]),
         "a card replacing an id of another shape")
    known = {int(k) for k in versions} | {v["number"] for v in run["known_versions"]}
    need(all(n in known for n in state["seen"].values()), "a repeat naming an unknown version")
    cands = state["candidates"]
    for c in cands:
        need(c["status"] == "proposing" or c["commit"] is not None or c["status"] in ("crashed", "dropped"),
             "a candidate past its proposal with no commit")
        need(c["status"] in ("proposing", "gating", "skipped", "crashed", "dropped") or c["number"] is not None,
             "a numbered step for a candidate with no number")
    in_holdout = [c for c in cands if c["status"] in ("holdout", "carded")]
    need(len(in_holdout) <= 1, "two candidates past the pick")
    need(all(state["picked"] and c["number"] == state["winner"] for c in in_holdout), "an unseen scoring not picked")
    need(state["winner"] is None or any(c["number"] == state["winner"] for c in cands), "a winner that is no candidate")
    work = state["work"]
    if work is not None:
        need(work["units"] >= 1 and work["lost"] >= 0, "work with no run unit")
        need(state["in_iteration"] or work["cand"] is None, "work for a candidate outside a try")
        need((work["cand"] is None) == (state["phase"] == "setup"), "work of the wrong phase")
        if work["cand"] is not None and 1 <= work["cand"] <= len(cands):
            want = {("child", "propose", None): "proposing", ("pregates", None, None): "gating",
                    ("child", "eval", "train"): "eval_train", ("child", "eval", "dev"): "eval_dev",
                    ("child", "eval", "holdout"): "holdout"}.get((work["op"], work["role"], work["split"]))
            need(want == cands[work["cand"] - 1]["status"], "work out of step with its candidate")
        need(work["cand"] is None or 1 <= work["cand"] <= len(state["candidates"]), "work for an unknown candidate")
        need((work["op"] == "child") == (work["role"] is not None), "work of the wrong shape")
        need(work["role"] != "eval" or work["split"] is not None, "an eval with no split")
        need(state["phase"] in ("setup", "iterating"), "work in a run that is not running")
        need(work["ceiling"] is None or (work["ceiling"] in spec.ceiling_checks and state["phase"] == "setup"
                                         and work["role"] == "eval" and work["split"] == "dev" and work["units"] == 1),
             "a free check that is not one of the loop's, or not a setup check")
    # 5.2 D4: one result per free check of the loop, by its index
    checks = [c["check"] for c in state["ceilings"]]
    need(len(set(checks)) == len(checks) and all(1 <= i <= len(spec.ceiling_checks) for i in checks),
         "a free check's result that is not one of the loop's")
    need(all((c["status"] == "ok") == (c["score"] is not None and c["item_mean"] is not None) for c in state["ceilings"]),
         "a free check's numbers out of step with its result")
    need((state["phase"] == "stopped") == (state["stop_reason"] is not None), "a stop reason out of step")
    need(not state["reused"] or run["reuse"] is not None, "a setup that reused scores it was never given")  # 5.2 BR
    if state["phase"] == "iterating":
        need(state["noise"] is not None, "no noise measurement")
        start = versions.get(str(state["run"]["start"]["number"]))
        need(start is not None and all(v is not None for v in start["scores"].values()), "setup not finished")
        need(versions[str(state["active"])]["holdout_items"] is not None, "an active version with no unseen scores")
    return spec


# --- the view model (C6's contract; written down in docs/briefs/s5-c5a-report.md) -------------------------------------------
VIEW_FORMAT = 1
SPLIT_VIEW = SPLIT_WORDS


def _scores_view(version: Mapping[str, Any]) -> dict:
    return {SPLIT_VIEW[s]: version["scores"][s] for s in loops.SPLITS}


def _unseen_mean(version: Mapping[str, Any] | None) -> float | None:
    """The mean unseen item score: the scale of the noise bar (paired item differences), which the primary metric
    need not share (review L4)."""
    items = version["holdout_items"] if version else None
    return statistics.fmean(items.values()) if items else None


def _now_label(runner: LoopRunner) -> str:
    s = runner.s
    if s["phase"] == "stopped":
        return "stopped"
    if s["waiting"]:
        return "waiting_for_slot"
    if s["phase"] in ("new", "setup"):
        return "setting_up"
    work = s["work"]
    if work is None:
        return "between_tries"
    if work["op"] == "pregates":
        return "checking_rules"
    if work["role"] == "propose":
        return "proposing"
    return {"train": "scoring_practice", "dev": "scoring_check", "holdout": "scoring_unseen"}[work["split"]]


def cost_outline(first_estimates: Mapping[str, float], *, best_of: int, repeats: int, reused: bool = False) -> dict:
    """RG: the setup's cost estimate before Hello, from the run's fixed first estimates (per run unit): the setup
    (practice once, the K check re-runs, the unseen items R times), and one try at most (best of N proposals, each scored
    on practice and check items, then the picked one R times on the unseen items). The unseen part is shown x R.
    5.2 BR: a setup that reuses the start version's stored unseen scores (`reused`) has no unseen part."""
    e = first_estimates
    unseen_one = e["eval:holdout"]
    return {"setup": e["eval:train"] + K_RERUNS * e["eval:dev"] + (0 if reused else repeats) * unseen_one,
            "per_try": best_of * (e["propose"] + e["eval:train"] + e["eval:dev"]) + repeats * unseen_one,
            "unseen_one_run": unseen_one, "unseen": repeats * unseen_one, "repeats": repeats, "best_of": best_of}


def _unit_scale(runner: LoopRunner) -> bool:
    """True when the item scores read as 0-1 shares (the check re-runs' means and every unseen item score known), so the
    bar can be said in points (x100)."""
    s = runner.s
    if s["noise"] is None or not all(0 <= m <= 1 for m in s["noise"]["dev_means"]):
        return False
    return all(0 <= x <= 1 for v in s["versions"].values() for x in (v["holdout_items"] or {}).values())


def _gain_view(runner: LoopRunner) -> dict:
    """RG: the smallest visible gain: the gate's own bar once a version was judged ("judged"), else the bar's run-to-run
    part from the start version's K check re-runs ("first_estimate", a lower bound), else unknown (None)."""
    s, spec, run = runner.s, runner.spec, runner.s["run"]
    margin = float(spec.budgets["fixed_margin"])
    bar, source = None, None
    if s["last_bar"] is not None:
        bar, source = s["last_bar"], "judged"
    elif s["noise"] is not None:
        try:
            bar = loop_gates.smallest_visible_gain(s["noise"]["dev_means"], dev_items=spec.splits["dev"],
                                              unseen_items=spec.splits["holdout"], margin=margin,
                                              repeats=run["repeats"])
            source = "first_estimate"
        except LoopError:
            bar = None
    k = len(s["noise"]["dev_means"]) if s["noise"] is not None else K_RERUNS
    return {"bar": bar, "source": source, "margin": margin, "check_items": spec.splits["dev"],
            "unseen_items": spec.splits["holdout"], "repeats": run["repeats"], "reruns": k,
            "points": _unit_scale(runner), "baseline": _start_is_baseline(run),
            # 5.2 D4: the story card's caveat until the first unseen look gives the full bar
            "rough": source == "first_estimate",
            "caveat": ROUGH_WORDS.format(k=k) if source == "first_estimate" else None}


def _start_is_baseline(run: Mapping[str, Any]) -> bool:
    return run["baseline"] is None or run["baseline"]["number"] == run["start"]["number"]


def _headroom_view(runner: LoopRunner) -> dict | None:
    """RG: the start version's place against the loop's headroom band, from its K check re-runs only (never the unseen
    items). None until those re-runs are scored, or when the score is not a 0-1 share."""
    s, spec, run = runner.s, runner.spec, runner.s["run"]
    if s["noise"] is None:
        return None
    found = loop_gates.headroom(s["noise"]["dev_means"], spec.headroom, spec.direction)
    if found is None:
        return None
    return {"share": found.share, "low": found.low, "high": found.high, "state": found.state,
            "version": run["start"]["number"], "baseline": _start_is_baseline(run), "direction": spec.direction}


def _repeats_view(runner: LoopRunner) -> dict:
    """RG: R and what the unseen scorings cost so far (every unseen eval of this run), and the part above one run each."""
    s = runner.s
    repeats = s["run"]["repeats"]
    unseen = sum(c["actual"] for c in s["costs"] if c["kind"] == "eval:holdout")
    return {"runs": repeats, "unseen_cost_usd": unseen, "extra_usd": unseen * (repeats - 1) / repeats}


# --- 5.2 D4: the outer loop's view (plan §7): free checks, fixed advice, the early band ------------------------------------
ADVICE_ID_RX = re.compile(r"[0-9a-f]{16}")
ROUGH_WORDS = "rough, from {k} re-runs"  # the early band's and the story card's caveat (K: the setup's own re-run count)


def _round(value: float) -> float:
    return round(float(value), 6)


def advice_id(run_id: str, sentence: str, numbers: Mapping[str, float]) -> str:
    """One piece of advice's id: the same run, sentence and numbers give the same id (so it is recorded once per change,
    and a refold or a restart plans nothing new), anything else another."""
    canon = json.dumps({"run": run_id, "sentence": sentence, "numbers": dict(numbers)}, sort_keys=True,
                       separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canon.encode("ascii")).hexdigest()[:16]


def _ceiling_rows(runner: LoopRunner) -> list[dict]:
    """Every free check of the loop with its result (status "waiting" until it ran), in loop.json's order."""
    found = {c["check"]: c for c in runner.s["ceilings"]}
    return [{"check": i, "name": name, "status": found[i]["status"] if i in found else "waiting",
             "score": found[i]["score"] if i in found else None,
             "item_mean": found[i]["item_mean"] if i in found else None}
            for i, name in enumerate(runner.spec.ceiling_checks, 1)]


def advice_of(runner: LoopRunner) -> list[dict]:
    """The advice that holds now, each a fixed sentence (`loop_gates.ADVICE`) with the numbers behind it and its suggested
    moves (`loop_gates.MOVES`). None of it changes the loop: it is for the user. Empty until the setup's K check re-runs
    are scored (every rule needs their noise)."""
    s, spec, run = runner.s, runner.spec, runner.s["run"]
    noise = s["noise"]
    if noise is None or not noise["dev_means"]:
        return []
    reruns, margin, direction = noise["dev_means"], float(spec.budgets["fixed_margin"]), spec.direction
    baseline = statistics.fmean(reruns)
    check_words = loops.split_label(spec, "dev")
    out: list[tuple[str, dict, tuple, str]] = []
    best = loop_gates.best_free_check([c["item_mean"] for c in s["ceilings"] if c["status"] == "ok"], direction)
    if loop_gates.little_room(baseline, best, reruns, reruns=len(reruns), margin=margin, direction=direction):
        out.append(("little_room", {"start": _round(baseline), "best_free": _round(best)},
                    loop_gates.advice_moves("little_room"),
                    "Little room: the starting version is within the noise of the best free check"))
    tried = [(int(key), v["sim"]["check_label"]) for key, v in sorted(s["versions"].items(), key=lambda kv: int(kv[0]))
             if v["sim"] is not None and v["parent"] is not None]
    labels = [label for _number, label in tried]
    n = int(run["plateau"])
    if loop_gates.plateaued(labels, n):
        last = max((number for number, label in tried if label is not None), default=0)
        out.append(("plateaued", {"n": n, "through_version": last}, loop_gates.advice_moves("plateaued"),
                    f"Plateaued: the last {n} tries were all within noise on the {check_words}"))
    found = loop_gates.headroom(reruns, spec.headroom, direction)
    side = loop_gates.band_side(found)
    if side is not None:
        words = "above" if side == "above_band" else "below"
        out.append((side, {"share": _round(found.share), "low": found.low, "high": found.high},
                    loop_gates.advice_moves(side, found.state),
                    f"{words.capitalize()} the band: the starting version scores {found.share:.2f} on the "
                    f"{check_words}, {words} the band of {found.low:.2f} to {found.high:.2f}"))
    return [{"id": advice_id(run["run_id"], sentence, numbers), "sentence": sentence, "text": text,
             "numbers": numbers, "moves": list(moves)} for sentence, numbers, moves, text in out]


# 5.2 D6: the advice's one fixed sentence; 5.2 DF-A: the agreed wording with the loop's noun ("items" when unknown)
WORN_TEXT = "A fresh set of unseen {noun} is needed: results are starting to fit the ones there are"


def worn_text(noun: str | None = None) -> str:
    return WORN_TEXT.format(noun=noun or "items")


def worn_advice(run_id: str, hygiene: Mapping[str, Any] | None, noun: str | None = None) -> list[dict]:
    """5.2 D6: the "unseen items worn" advice while the unseen items' looks are at the fresh-set number (lineage.hygiene_view
    says fresh_set_needed), with D4's moves (more data, relabel data, stop). Its numbers leave the look count out, so it
    is one advice per run, unseen set size, limit and dataset segment: recorded once per change, never per look."""
    if not isinstance(hygiene, Mapping) or hygiene.get("state") != "fresh_set_needed":
        return []
    numbers = {"n": int(hygiene["unseen"]), "fresh_at": int(hygiene["fresh_at"]), "segment": int(hygiene["segment"] or 0)}
    return [{"id": advice_id(run_id, "unseen_worn", numbers), "sentence": "unseen_worn", "text": worn_text(noun),
             "numbers": numbers, "moves": list(loop_gates.advice_moves("unseen_worn"))}]


def _rough_band(runner: LoopRunner, gain: Mapping[str, Any]) -> dict | None:
    """The early noise band, from version 0: until the first candidate's unseen look gives the gate's full bar, the
    band's half width is the bar's run-to-run part from the setup's K check re-runs (`smallest_visible_gain`: max(margin,
    2·sqrt(2)·σ_run moved to the unseen set's size)), centred on the starting version's unseen score. It leaves out the
    item-to-item spread (SE_items) that the full bar adds from a candidate's own item differences, so the full bar is
    usually wider: hence "rough"."""
    s = runner.s
    if s["last_bar"] is not None or gain["source"] != "first_estimate" or gain["bar"] is None:
        return None
    k = len(s["noise"]["dev_means"])
    start = runner._version(s["run"]["start"]["number"])
    return {"center": _unseen_mean(start), "half_width": gain["bar"], "reruns": k, "label": ROUGH_WORDS.format(k=k),
            "version": start["number"]}


def view_model(runner: LoopRunner) -> dict:
    """What the loop page and the promotion card need: numbers and fixed labels only (plus the feed's sentences)."""
    s = runner.s
    spec = runner.spec
    run = s["run"]
    start = runner._version(run["start"]["number"])
    active = runner._version(s["active"])
    card = runner.pending_card()
    pin_looks = s["looks"][run["pin_hash"]]
    looks = {SPLIT_VIEW[x]: pin_looks[x] + run["prior_looks"][x] for x in loops.SPLITS}
    baseline = run["baseline"]
    baseline_view = ({"version": baseline["number"], **{SPLIT_VIEW[x]: baseline[x] for x in loops.SPLITS}}
                     if baseline is not None else {"version": start["number"], **_scores_view(start)})
    trying = next((c["number"] for c in reversed(s["candidates"]) if c["number"] is not None
                   and c["status"] not in TERMINAL - {"scored"}), None) \
        if s["in_iteration"] else None
    best = runner._version(card["version"]) if card else active
    best_label = None
    # on the bar's own scale (mean item scores), so only against a baseline with item scores: the start version
    base_mean = _unseen_mean(start) if baseline is None else None
    best_mean = _unseen_mean(best)
    baseline_view["unseen_mean"] = base_mean
    if s["last_bar"] is not None and best_mean is not None and base_mean is not None:
        diff = best_mean - base_mean
        diff = diff if spec.direction == "max" else -diff
        best_label = "better" if diff > s["last_bar"] else "worse" if diff < -s["last_bar"] else "within_noise"
    per_iteration: dict[int, float] = {}
    for cost in s["costs"]:
        per_iteration[cost["iteration"]] = per_iteration.get(cost["iteration"], 0.0) + cost["actual"]
    points = []
    for key in sorted(s["versions"], key=int):
        version = s["versions"][key]
        if all(v is None for v in version["scores"].values()):
            continue
        judgement = version["judgement"]
        points.append({"version": version["number"], "parent": version["parent"], "status": version["status"],
                       **_scores_view(version), "unseen_mean": _unseen_mean(version),
                       "label": judgement["label"] if judgement else None,
                       "improvement": judgement["improvement"] if judgement else None,
                       "bar": judgement["bar"] if judgement else None})
    tries = []
    for entry in s["iterations_log"]:
        tries.append({**entry, "cost_usd": per_iteration.get(entry["iteration"], 0.0)})

    gain = _gain_view(runner)
    noise_band = ({"center": _unseen_mean(active), "half_width": s["last_bar"]}
                  if s["last_bar"] is not None and _unseen_mean(active) is not None else None)
    rough_band = _rough_band(runner, gain)

    def card_view(c: Mapping[str, Any]) -> dict:
        return {"id": c["id"], "version": c["version"], "parent": c["parent"], "against": c["against"],
                "improvement": c["improvement"], "bar": c["bar"], "unseen_items": c["items"],
                "unseen_looks": c["looks"], "cost_usd": c["cost"], "status": c["status"], "replaces": c["replaces"],
                "gates": [{k: g[k] for k in ("gate", "passed", "reason", "code")} for g in c["gates"]],  # (D1: the
                "commit": runner._version(c["version"])["commit"]}  # gate numbers go to the lineage, not the card)
    return {
        "format": VIEW_FORMAT,
        "run_id": run["run_id"],
        "started_at": run["started_at"],  # E-5: epoch seconds, like the feed's "at"
        "loop": {"name": spec.name, "goal": spec.goal, "noun": spec.item_noun, "noun_plural": spec.item_noun_plural,
                 "primary": spec.primary, "direction": spec.direction, "rung": spec.rung},
        "labels": {SPLIT_VIEW[x]: loops.split_label(spec, x) for x in loops.SPLITS},
        "status": "stopped" if s["phase"] == "stopped" else "setting_up" if s["phase"] in ("new", "setup")
        else "running",
        "stop_reason": s["stop_reason"],
        "story": {
            "active": {"version": active["number"], **_scores_view(active)},
            "pending": ({"version": card["version"], "unseen": runner._version(card["version"])["scores"]["holdout"],
                         "improvement": card["improvement"], "bar": card["bar"]} if card else None),
            "baseline": baseline_view,
            "best_vs_baseline": best_label,
            "now": {"step": _now_label(runner), "iteration": s["iteration"], "iterations": run["iterations"],
                    "trying_version": trying, "building_on": s["parent"], "waiting_for_ok": card is not None,
                    "spent_usd": s["spent"], "cost_cap_usd": run["cost_cap_usd"], "best_of": run["best_of"]},
            "needs": ({"kind": "approve", "version": card["version"], "card_id": card["id"]} if card
                      else {"kind": "nothing", "version": None, "card_id": None}),
            "advice": advice_of(runner),  # 5.2 D4: summary level (one line on the loop card); moves: detail level
        },
        "chart": {
            "points": points,
            "baseline": baseline_view,
            "noise_band": noise_band,
            # 5.2 D4 (detail level): the free checks' lines next to the baseline (check items), and the early band
            "ceilings": _ceiling_rows(runner),
            "rough_band": rough_band,
            "band": "full" if noise_band is not None else "rough" if rough_band is not None else None,
            "cost_per_iteration": [{"iteration": i, "usd": usd} for i, usd in sorted(per_iteration.items())],
        },
        "tries": tries,
        "feed": [dict(e, details=dict(e["details"])) for e in reversed(s["feed"])],
        "card": card_view(card) if card else None,
        "superseded": [card_view(c) for c in s["cards"] if c["status"] == "superseded"],
        "looks": looks,
        "spent_usd": s["spent"],
        "cost_cap_usd": run["cost_cap_usd"],
        "streaks": {"turndowns": s["turndowns"], "crashes": s["crashes"], "plateau": run["plateau"],
                    "crash_limit": MAX_CRASHES},
        "repeats": _repeats_view(runner),
        "headroom": _headroom_view(runner),
        "gain": gain,
        **_d5_view(runner),  # 5.2 D5 (detail level): declared slices, weakness groups, the cost/score trade-off points
    }


def _d5_view(runner: LoopRunner) -> dict:
    """5.2 D5: the declared slices (their names: the wiring masks them at semi and full, as a free check's), how many
    undeclared slice names were dropped, each scored version's weakness groups on the check items (counts and indexes:
    "weakest: 3 of 12 slices"), and the trade-off chart's points: cost per run against the check score, per version."""
    s, spec = runner.s, runner.spec
    weak, points = [], []
    for key in sorted(s["versions"], key=int):
        v = s["versions"][key]
        dev = (v.get("stats") or {}).get("dev")
        if dev is None:
            continue
        points.append({"version": v["number"], "status": v["status"], "cost_per_run": dev["run_cost"],
                       "check": v["scores"]["dev"]})
        if spec.slices is not None:
            found = loop_gates.weakness(dev["slices"], names=spec.slices, margin=spec.slice_margin,
                                        direction=spec.direction)
            if found is not None:
                weak.append({"version": v["number"], **found})
    slices = None if spec.slices is None else {
        "names": list(spec.slices), "count": len(spec.slices), "margin": spec.slice_margin,
        "min_items": loop_gates.SLICE_MIN_ITEMS}
    return {"slices": slices, "slices_ignored": s.get("slices_ignored", 0), "weakness": weak[-200:],
            "tradeoff": {"points": points[-200:], "share": spec.cost_share, "sigmas": loop_gates.COST_SIGMAS}}
