"""Stage 5.2 D1: the lasting lineage store and the loop-version id (docs/v5-stage5-2-plan.md §4, §6's state set, §11;
docs/briefs/s5-2-d1-lineage.md; docs/briefs/s5-2-dx-report.md (b)).

Pure: no files, no git, no clocks. `loop_wiring.LoopWiring` owns the files (one append-only JSON-lines file per loop repo,
`<launch folder>/loops/lineage/<repo id without "h:">.jsonl`) and calls these functions:

- `fold(raw)`: read a file's bytes into a `Store`. Every line carries `seq` and `prev` (the sha256 of the line before it,
  GENESIS for the first); a broken chain, a bad line, an unknown event or a field that is not a number, a hash or a fixed
  label refuses the whole file (`LineageError`): nothing is guessed and nothing is rewritten. `split_torn(raw)` first
  takes off a torn final segment (no newline, or zero bytes): the one cut a power loss makes (fix round 4). The chain
  catches accidents (a cut, an edit by hand, a disk error), not a writer who has the file: anyone who can write it can
  re-chain it. The wiring keeps each repo's head (seq, last hash, highest number) in the state file as a second record.
- `plan_sync(store, meta, state, now)`: the events that bring the store up to one run's runner record: a new entry and
  its appearance for each version not seen yet, a `state.changed` for each runner status change, and the active version
  (see below). Every appearance field is compared, not only the status (fix round 1). Idempotent: a failed write is
  simply planned again on the next save.
- `migrate(doc, now, driver_shas)`: the one-time conversion of today's `loops` state (the per-repo `versions` list first,
  so versions of pruned runs are found, then each kept run), as events per repo, with a report of counts only.
- `loop_version_id(fields)`: `lv1:` + sha256 of the canonical JSON of exactly LV_FIELDS (None when any is unknown).
- `archive_plan` / `compact`: the cap (MAX_ENTRIES per repo): the oldest `rejected` entries go to an archive file first,
  then the oldest `retired` that were never active, then the other retired; never `active`, `approved`, `shadow`,
  `candidate` nor a protected (in use) entry.

The state set (one for D1 and D3, in merge order): candidate < rejected < approved < shadow < retired < active, plus
`was_active`. D1 writes candidate, rejected, approved, retired and active; shadow is D3's. **Active** comes only from the
dashboard's own record: a run holding an approved version names the runner's `active`, recorded once per (run, version)
as a set-active line; the last set-active line in file order wins (no wall clock; fix round 5). Only the migration orders
runs by their creation time. Never `meta.mirror_target` and never the `mc-loop/active` ref (plan §6, M1). A version still
`candidate` when its run stops is `rejected` with the decision `stopped` (fix round 6).

An entry holds numbers, hashes and fixed labels only (plan §11): no paths, no gate reasons (a reason may quote an export
error or a check name), no text a writer or a grader chose.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from core.agents import loop_gates, loop_runner, loops

FORMAT = 1
NOT_RECORDED = "not_recorded"
GENESIS = "0" * 64
STATES = ("candidate", "rejected", "approved", "shadow", "retired", "active")
STATE_RANK = {s: i for i, s in enumerate(STATES)}
D1_STATES = frozenset({"candidate", "rejected", "approved", "retired", "active"})  # what D1's sync wrote (D3: shadow
# and active come only from a promotion line)
DECISIONS = ("gate", "user", "superseded", "stopped")  # stopped: still a candidate when its run stopped (fix round 6)
EVENT_TYPES = ("entry.created", "appearance.added", "state.changed", "archived", "promotion",
               "ceiling.scored", "advice.shown", "next_action",  # 5.2 D4: the outer loop's three (no entry id)
               "ab",  # 5.2 D5: an A/B comparison's start (Hello) and end (no entry id: never archived)
               "dataset",  # 5.2 D6: a grader pin's dataset version seen or changed (no entry id: never archived)
               "looks")  # 5.2 DF-A fix round (M1): a pin's whole unseen-look count, ahead of each unseen scoring
# 5.2 D6 (plan §9): the dataset's segments, one line each time an eval file reports a dataset version its grader pin has
# not had last: `seen` (the pin's first version: segment 1) or `changed` (a new segment, with its reason from
# loops.DATASET_REASONS). The version string itself is never kept: `old` and `new` are dataset_hash()es and the pages show
# the segment number. `looks_at` is the pin's unseen look count at which the segment starts (the looks before it belong to
# the segments before); `looks_carried` is how many looks the moved former unseen items take with them, or
# NOT_REPORTED when the grader did not say how many moved (never a guess). Counts and fixed labels only.
DATASET_ACTIONS = ("seen", "changed")
DATASET_KEYS = ("pin_hash", "action", "old", "new", "segment", "reason", "version", "looks_at", "moved_from_unseen",
                "looks_carried", "new_items", "to_shadow", "shadow_waiting")
DATASET_COUNTS = ("moved_from_unseen", "looks_carried", "new_items", "to_shadow")
NOT_REPORTED = "not_reported"
DATASET_SALT = "mc-dataset-v1"
# 5.2 D5 (plan §8): an A/B comparison, two lines: `ab_started` (signed under mc-ab-v1; verdict "running") and `ab_ended`
# (no purpose; its answer, or why it has none). Versions A and B are named by their ids only (their entries may later be
# archived: the lines are not tied to an entry, so the cap's archive never moves them, as the outer loop's). One A/B per
# repo at a time: a start while one runs, or an end for another, refuses the file. Numbers and fixed labels only.
AB_ACTIONS = ("ab_started", "ab_ended")
AB_PURPOSE = "mc-ab-v1"
AB_SPLITS = ("dev", "holdout")
AB_VERDICTS = ("running", "better", "worse", "within_noise", "ended_early", "over_cap", "failed")
AB_KEYS = ("pin_hash", "items", "cost_cap_usd", "spent_usd", "looks", "verdict", "improvement", "bar", "a_mean", "b_mean")
AB_ID = re.compile(r"[0-9a-f]{16}")
# 5.2 D4 (plan §7): the outer loop's typed lines, numbers and fixed labels only, never tied to an entry (so the cap's
# archive never moves them). `ceiling.scored`: one free check's result at a run's setup, by its index (never its name);
# `advice.shown`: one piece of advice, once per change (its id is a hash of the run, the sentence and its numbers);
# `next_action`: what the user did next, from a fixed list, linked to the advice it follows (one per advice). Stage 6.3
# scores the advice from these lines.
CEILING_STATUSES = ("ok", "not_free", "failed")
ADVICE_NUMBER_KEYS = frozenset({"start", "best_free", "n", "through_version", "share", "low", "high",
                                "fresh_at", "segment"})  # 5.2 D6: the worn advice's
ADVICE_ID = re.compile(r"[0-9a-f]{16}")
# 5.2 D3 (plan §6): the promotion moves, each one line: a shadow starts (Hello) and ends (its result, or ended early), a
# version goes live (Hello) or is put back (a revert, Hello). Folded in file order: the active version is the last
# go-live or revert, never the run's own record (approval is no longer going live) and never the mc-loop/active ref (M1)
PROMOTION_ACTIONS = ("shadow_started", "shadow_ended", "go_live", "revert")
PROMOTION_PURPOSES = ("mc-shadow-v1", "mc-golive-v1", "mc-revert-v1")  # the Hello purpose a move was signed under
SIGNED_UNDER = {"shadow_started": "mc-shadow-v1", "go_live": "mc-golive-v1", "revert": "mc-revert-v1"}
SHADOW_VERDICTS = ("running", "no_worse", "worse", "ended_early", "over_cap", "failed")
SHADOW_KEYS = ("pin_hash", "batch", "items", "needed", "margin", "cost_cap_usd", "spent_usd", "verdict", "mean_diff",
               "lower")
# 5.2 D3q: optional on a shadow's numbers. `tree`: the git tree id of the grader's immutable/shadow/ at the pin (L3:
# the fresh batches are keyed on the days, not the pin; a line from before D3q has none and is keyed on its pin_hash).
# `spent_about`: true when a killed eval's spend is the last running cost read with no count of calls in flight (L2).
SHADOW_OPTIONAL = ("tree", "spent_about")
SOURCES = ("run", "migrated_run", "versions_list")  # where an entry was first seen
MAX_ENTRIES = 5000  # per repo (plan §4); a module constant tests lower
LOW_WATER = 0.9  # D1 review 2: past the cap, archive down to 90% of it (one archive file per ~500 entries, not per save)
MAX_LINE_BYTES = 64 * 1024
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_APPEARANCES = 1000  # per entry (one id seen in more runs than this keeps its newest appearances only)
SIM_FORMAT = 1  # 5.2 D2: the typed self-improvement summary's format (5.1, with none, was 0); in the loop-version id
WRITER_SEED = "no_seed"  # the writer model takes no seed, and the record says so
LV_FIELDS = ("best_of", "cost_cap_usd", "driver_sha256", "eval_model", "iterations", "loop_wall_s", "outer_rules",
             "plateau", "proposer_template", "repeats", "sim_format", "writer_model")
SPLITS = ("train", "dev", "holdout")
# the runner's version status -> (the plan §6 state, the decision). A start is not decided in its run (decision None);
# an approved version is `approved` until the active rule makes it `active` (and `retired` once replaced)
STATE_OF = {
    "start": ("retired", None), "candidate": ("candidate", None), "carded": ("candidate", None),
    "approved": ("approved", "user"), "superseded": ("rejected", "superseded"), "turned_down": ("rejected", "gate"),
    "not_picked": ("rejected", "gate"), "crashed": ("rejected", "gate"), "rejected": ("rejected", "user"),
    "dropped": ("rejected", "user"),
}
RUNNER_STATUSES = frozenset(STATE_OF)
# fix round 9: a gate's name, code and numbers keys are checked against the fixed sets (anything else is "other"; unknown
# numbers keys are counted under "other"), so no text a gate or a check chose can reach the file
OTHER = "other"
GATE_NAMES = frozenset({*loop_runner.GATE_NAMES, OTHER})
GATE_CODES = frozenset({*loop_runner.REASON_LABELS, OTHER})
GATE_NUMBER_KEYS = frozenset({
    "outside", "version", "files", "total", "biggest_file", "longest_line", "added", "changed", "failed",
    "improvement", "bar", "se_items", "sigma_run", "sigma_scaled", "sigma", "k", "items", "repeats",
    "mean_diff", "better", "worse", "ties", "p", "broke", "allowance",
    "groups", "dev_groups_eff",  # D0b2: the unseen group count G, the check side's effective group count (no labels)
    "earlier",  # D2: the skip rule's count of earlier tries of the kind that made no clear difference
    # D5: the slice guard's (slice INDEXES and counts, never a name) and the cost and quality rule's
    "slices", "judged", "too_small", "not_measured", "slice", "drop", "allowed",
    "no_count", "z",  # D5 fix round: slices with no item count, the family's z
    "share", "candidate_cost", "parent_cost", "cost_ratio", "cost_bar",
    OTHER})

HEX40_64 = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
ID_RX = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64}):(?:[0-9a-f]{64}|none)")
LV_RX = re.compile(r"lv1:[0-9a-f]{64}")
RUN_ID_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
LABEL_RX = re.compile(r"[a-z][a-z0-9_]{0,39}")
REPO_RX = re.compile(r"h:([0-9a-f]{16})")
ARCHIVE_RX = re.compile(r"[0-9a-f]{16}\.archive-[1-9][0-9]{0,5}\.jsonl")
MAX_NUMBER = 999_999


class LineageError(ValueError):
    """A lineage file that may not be trusted (a broken chain, a bad line, a field of the wrong shape)."""


def version_id(commit: str, tree_hash: str | None) -> str:
    return f"{commit}:{tree_hash or 'none'}"


def file_stem(repo_id: str) -> str | None:
    """The file name stem of a repo's lineage: its id without "h:" (16 hex), or None for anything else."""
    m = REPO_RX.fullmatch(repo_id) if isinstance(repo_id, str) else None
    return m.group(1) if m else None


# --- the loop-version id (plan §4, DX (b)) -----------------------------------------------------------------------------------
def loop_version_id(fields: Mapping[str, Any] | None) -> str | None:
    """lv1: + sha256 of the canonical JSON (sorted keys, no whitespace, ASCII, no NaN) of exactly LV_FIELDS. None when a
    field is missing, unknown or not plain: a version never gets an id that could equal a real one by accident."""
    if not isinstance(fields, Mapping) or set(fields) != set(LV_FIELDS):
        return None
    if any(v is None or v == NOT_RECORDED or isinstance(v, (dict, list)) for v in fields.values()):
        return None
    try:
        canon = json.dumps(dict(fields), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return "lv1:" + hashlib.sha256(canon.encode("ascii")).hexdigest()


def lv_fields(meta: Mapping[str, Any], run: Mapping[str, Any], driver_sha256: str | None) -> dict:
    """The 12 fields of a run's loop-version id: the template version, driver.md's hash (at the run's start commit, capped
    as the proposer reads it), the SIM format, best_of, the caps, the plateau K, the repeats, the two models and the outer
    rules version. The pin hash and loop.json's sha are recorded beside the id, never in it."""
    models = meta.get("models") if isinstance(meta.get("models"), Mapping) else {}
    template = meta.get("template_version")
    return {"proposer_template": template if isinstance(template, str) and SHA256.fullmatch(template) else None,
            "driver_sha256": driver_sha256 if isinstance(driver_sha256, str) and SHA256.fullmatch(driver_sha256)
            else None,
            "sim_format": SIM_FORMAT, "best_of": run.get("best_of"), "iterations": run.get("iterations"),
            "cost_cap_usd": run.get("cost_cap_usd"), "loop_wall_s": run.get("loop_wall_s"),
            "plateau": run.get("plateau"), "repeats": run.get("repeats"),
            "writer_model": models.get("proposer"), "eval_model": models.get("eval"),
            "outer_rules": loop_gates.OUTER_RULES_VERSION}


# --- lines and the chain -------------------------------------------------------------------------------------------------
def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def line_bytes(seq: int, prev: str, etype: str, at: float, data: Mapping) -> bytes:
    """One line (without its newline): {at, data, prev, seq, type}, canonical. Refuses data that would not fold back."""
    _check_event(etype, data, first=seq == 1)
    raw = canonical({"at": float(at), "data": data, "prev": prev, "seq": seq, "type": etype})
    if len(raw) > MAX_LINE_BYTES:
        raise LineageError("A lineage line is too long.")
    return raw


def chain_hash(raw_line: bytes) -> str:
    return hashlib.sha256(raw_line).hexdigest()


def encode_events(events: Iterable[tuple[str, float, Mapping]], seq: int = 0, prev: str = GENESIS) -> tuple[bytes, int, str]:
    """Events -> the bytes to append (each line ends with a newline), the last seq and the last line's hash."""
    out = []
    for etype, at, data in events:
        seq += 1
        raw = line_bytes(seq, prev, etype, at, data)
        out.append(raw + b"\n")
        prev = chain_hash(raw)
    return b"".join(out), seq, prev


# --- field checks (numbers, hashes and fixed labels only) --------------------------------------------------------------------
def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and abs(v) <= 1e15


def _int(v, lo=0, hi=10 ** 12) -> bool:
    return type(v) is int and lo <= v <= hi


def _opt(check):
    return lambda v: v is None or check(v)


def _nr(check):
    return lambda v: v == NOT_RECORDED or check(v)


def _id(v) -> bool:
    return isinstance(v, str) and ID_RX.fullmatch(v) is not None


def _commit(v) -> bool:
    return isinstance(v, str) and HEX40_64.fullmatch(v) is not None


def _sha(v) -> bool:
    return isinstance(v, str) and SHA256.fullmatch(v) is not None


def _run_id(v) -> bool:
    return isinstance(v, str) and RUN_ID_RX.fullmatch(v) is not None


def _label(v) -> bool:
    return isinstance(v, str) and LABEL_RX.fullmatch(v) is not None


def _enum(*values):
    allowed = frozenset(values)
    return lambda v: isinstance(v, str) and v in allowed


def _edit(v) -> bool:
    return isinstance(v, dict) and set(v) == {"files", "added", "removed"} and all(_int(x) for x in v.values())


def _scores(v) -> bool:
    return isinstance(v, dict) and set(v) == set(SPLITS) and all(x is None or _num(x) for x in v.values())


def _judgement(v) -> bool:
    return isinstance(v, dict) and set(v) == {"improvement", "bar", "label", "against"} and _num(v["improvement"]) \
        and _num(v["bar"]) and _enum("better", "worse", "within_noise")(v["label"]) and _int(v["against"], 1, MAX_NUMBER)


def _gate_numbers(v) -> bool:
    return isinstance(v, dict) and len(v) <= 24 and all(k in GATE_NUMBER_KEYS and _num(x) for k, x in v.items())


def _gates(v) -> bool:
    return isinstance(v, list) and len(v) <= 24 and all(
        isinstance(g, dict) and set(g) == {"gate", "passed", "code", "numbers"} and g["gate"] in GATE_NAMES
        and type(g["passed"]) is bool and g["code"] in GATE_CODES and (g["numbers"] is None or _gate_numbers(g["numbers"]))
        for g in v)


def _seeds(v) -> bool:
    return isinstance(v, dict) and set(v) == {"eval", "start_id", "writer"} and v["eval"] == NOT_RECORDED \
        and (v["start_id"] == NOT_RECORDED or _id(v["start_id"])) and v["writer"] == WRITER_SEED


def _was_active(v) -> bool:
    return type(v) is bool or v == NOT_RECORDED


def _shadow_numbers(v) -> bool:
    """5.2 D3: a shadow's numbers (counts, the margin, the cap, the spend, the verdict, the difference and its bound)."""
    return isinstance(v, dict) and set(SHADOW_KEYS) <= set(v) and set(v) - set(SHADOW_KEYS) <= set(SHADOW_OPTIONAL) \
        and ("tree" not in v or _commit(v["tree"])) and ("spent_about" not in v or v["spent_about"] is True) \
        and _sha(v["pin_hash"]) and _int(v["batch"], 1, 10 ** 6) \
        and _int(v["items"], 0, 10 ** 6) and _int(v["needed"], 0, 10 ** 6) and _num(v["margin"]) and v["margin"] > 0 \
        and _num(v["cost_cap_usd"]) and v["cost_cap_usd"] >= 0 and _num(v["spent_usd"]) and v["spent_usd"] >= 0 \
        and _enum(*SHADOW_VERDICTS)(v["verdict"]) and _opt(_num)(v["mean_diff"]) and _opt(_num)(v["lower"])


def _ab_numbers(v) -> bool:
    """5.2 D5: an A/B's numbers (the pin, the item count, the cap, the spend, the looks it counted, its verdict and, once
    answered, the improvement of B over A, the bar and each version's mean)."""
    return isinstance(v, dict) and set(v) == set(AB_KEYS) and _sha(v["pin_hash"]) and _int(v["items"], 0, 10 ** 6) \
        and _num(v["cost_cap_usd"]) and v["cost_cap_usd"] >= 0 and _num(v["spent_usd"]) and v["spent_usd"] >= 0 \
        and _int(v["looks"], 0, 10 ** 6) and _enum(*AB_VERDICTS)(v["verdict"]) \
        and all(_opt(_num)(v[k]) for k in ("improvement", "bar", "a_mean", "b_mean")) \
        and (v["verdict"] in ("better", "worse", "within_noise")) == (v["improvement"] is not None
                                                                       and v["bar"] is not None)


def _kind(v) -> bool:
    """5.2 D2: a try's kind, both sides: the writer's claimed word, the derived one, the mismatch flag and the edit's
    counts (loop_gates.SHAPE_KEYS; never a path)."""
    return isinstance(v, dict) and set(v) == {"claimed", "derived", "mismatch", "shape"} \
        and _enum(*loop_gates.CLAIMED_KINDS)(v["claimed"]) and _opt(_enum(*loop_gates.TRY_KINDS))(v["derived"]) \
        and (v["mismatch"] is None or type(v["mismatch"]) is bool) \
        and (v["shape"] is None or (isinstance(v["shape"], dict) and set(v["shape"]) == set(loop_gates.SHAPE_KEYS)
                                    and all(_int(x, 0, 10 ** 9) for x in v["shape"].values())))


def _sim(v) -> bool:
    """5.2 D2: an appearance's SIM numbers: how many target slices (a count: slice names are never stored, plan §11) and
    better, worse or within the noise on the check items against its parent."""
    return isinstance(v, dict) and set(v) == {"targets", "check_label"} \
        and _opt(lambda n: _int(n, 0, loop_gates.MAX_TARGETS))(v["targets"]) \
        and _opt(_enum(*loop_gates.CHECK_LABELS))(v["check_label"])


APPEARANCE = {
    "run_id": _nr(_run_id), "number": lambda v: _int(v, 1, MAX_NUMBER), "iteration": _nr(lambda v: _int(v, 0, 10 ** 6)),
    "status": _nr(_enum(*RUNNER_STATUSES)), "parent_id": _nr(_opt(_id)), "scores": _nr(_scores),
    "judgement": _nr(_opt(_judgement)), "gates": _nr(_gates), "cost_usd": _nr(lambda v: _num(v) and v >= 0),
    "unseen_looks": _nr(_opt(lambda v: _int(v, 0, 10 ** 6))), "seeds": _nr(_seeds), "loop_version_id": _opt(
        lambda v: isinstance(v, str) and LV_RX.fullmatch(v) is not None), "pin_hash": _nr(_sha),
    "loop_sha": _nr(_opt(_sha)), "proposed_at": _nr(_opt(_num)), "decided_at": _opt(_num),
    "sim": _opt(_sim),  # 5.2 D2 (absent on lines written before D2)
}
APPEARANCE_UPDATE = ("status", "scores", "judgement", "gates", "cost_usd", "unseen_looks", "decided_at", "sim")
ENTRY = {
    "id": _id, "commit": _commit, "tree_hash": _opt(_sha), "rules_id": _opt(_sha), "made_from": _nr(_opt(_id)),
    "parent_id": _nr(_opt(_id)), "source": _enum(*SOURCES), "state": _enum(*STATES), "decision": _nr(_opt(_enum(*DECISIONS))),
    "was_active": _was_active, "edit": _nr(_opt(_edit)), "first_seen": _nr(_opt(_num)),
    "kind": _opt(_kind),  # 5.2 D2 (absent on lines written before D2; None for a start version and older records)
}
# 5.2 D2: the fields a line written before D2 does not have (a file folds back the same either way)
ENTRY_OPTIONAL = frozenset({"kind"})
APPEARANCE_OPTIONAL = frozenset({"sim"})


def _fields_ok(value, spec: Mapping, partial: bool = False, optional: frozenset = frozenset()) -> bool:
    if not isinstance(value, dict):
        return False
    if partial:
        if set(value) - set(spec):
            return False
    elif not set(spec) - optional <= set(value) <= set(spec):
        return False
    return all(spec[k](v) for k, v in value.items())


def _check_event(etype: str, data, first: bool) -> None:
    def bad(what: str):
        raise LineageError(f"A lineage line is not valid ({what}).")
    if etype not in EVENT_TYPES or not isinstance(data, dict):
        bad("an unknown event")
    if etype == "entry.created":
        if not _fields_ok(data, ENTRY, optional=ENTRY_OPTIONAL):
            bad("an entry")
        if data["id"] != version_id(data["commit"], data["tree_hash"]) or data["rules_id"] != data["tree_hash"]:
            bad("an entry id that is not its commit and tree")
        if data["state"] == "active":  # fix round 12: active only through a set-active line
            bad("an entry created active")
    elif etype == "appearance.added":
        if set(data) != {"id", "appearance"} or not _id(data["id"]) \
                or not _fields_ok(data["appearance"], APPEARANCE, optional=APPEARANCE_OPTIONAL):
            bad("an appearance")
    elif etype == "state.changed":
        keys = {"id", "state", "decision", "was_active", "run_id", "number", "appearance", "active_created"}
        if not isinstance(data, dict) or set(data) != keys or not _id(data["id"]) or not _enum(*STATES)(data["state"]) \
                or not _nr(_opt(_enum(*DECISIONS)))(data["decision"]) or not _was_active(data["was_active"]) \
                or not _opt(_run_id)(data["run_id"]) or not _opt(lambda v: _int(v, 1, MAX_NUMBER))(data["number"]) \
                or not (data["appearance"] is None or _fields_ok(
                    data["appearance"], {k: APPEARANCE[k] for k in APPEARANCE_UPDATE}, partial=True)) \
                or not _opt(_num)(data["active_created"]):
            bad("a state change")
        if data["appearance"] is not None and (data["run_id"] is None or data["number"] is None):
            bad("a state change's appearance without its run")
        if data["number"] is not None and data["appearance"] is None:
            bad("a state change's number without its appearance")
        if data["state"] == "active" and data["was_active"] is not True:  # fix round 12
            bad("an active version that was never active")
    elif etype == "promotion":
        if set(data) != {"action", "id", "active", "purpose", "shadow"} or not _enum(*PROMOTION_ACTIONS)(data["action"]) \
                or not _id(data["id"]) or not _opt(_id)(data["active"]) \
                or not _opt(_enum(*PROMOTION_PURPOSES))(data["purpose"]) \
                or not (data["shadow"] is None or _shadow_numbers(data["shadow"])):
            bad("a promotion")
        if data["purpose"] != SIGNED_UNDER.get(data["action"]):  # each move under its own purpose; a shadow's end: none
            bad("a promotion under another purpose")
        if (data["shadow"] is None) != (data["action"] in ("go_live", "revert")):
            bad("a promotion's shadow numbers")
        if data["action"] == "shadow_started" and data["shadow"]["verdict"] != "running":
            bad("a shadow that starts with a result")
        if data["action"] == "shadow_ended" and data["shadow"]["verdict"] == "running":
            bad("a shadow that ends without a result")
    elif etype == "ceiling.scored":
        if set(data) != {"run_id", "pin_hash", "check", "status", "score", "item_mean"} or not _run_id(data["run_id"]) \
                or not _sha(data["pin_hash"]) or not _int(data["check"], 1, 100) \
                or not _enum(*CEILING_STATUSES)(data["status"]) or not _opt(_num)(data["score"]) \
                or not _opt(_num)(data["item_mean"]) \
                or (data["status"] == "ok") != (data["score"] is not None and data["item_mean"] is not None):
            bad("a free check's result")
    elif etype == "advice.shown":
        if set(data) != {"advice_id", "run_id", "sentence", "numbers", "moves"} \
                or not isinstance(data["advice_id"], str) or not ADVICE_ID.fullmatch(data["advice_id"]) \
                or not _run_id(data["run_id"]) or not _enum(*loop_gates.ADVICE)(data["sentence"]) \
                or not isinstance(data["numbers"], dict) or set(data["numbers"]) - ADVICE_NUMBER_KEYS \
                or not all(_num(v) for v in data["numbers"].values()) or not isinstance(data["moves"], list) \
                or not 1 <= len(data["moves"]) <= len(loop_gates.MOVES) \
                or len(set(data["moves"])) != len(data["moves"]) \
                or not all(_enum(*loop_gates.MOVES)(m) for m in data["moves"]):
            bad("a piece of advice")
    elif etype == "next_action":
        if set(data) != {"advice_id", "run_id", "action"} or not isinstance(data["advice_id"], str) \
                or not ADVICE_ID.fullmatch(data["advice_id"]) or not _run_id(data["run_id"]) \
                or not _enum(*loop_gates.NEXT_ACTIONS)(data["action"]):
            bad("what the user did next")
    elif etype == "ab":  # 5.2 D5
        if set(data) != {"ab_id", "action", "a", "b", "split", "purpose", "numbers"} \
                or not isinstance(data["ab_id"], str) or not AB_ID.fullmatch(data["ab_id"]) \
                or not _enum(*AB_ACTIONS)(data["action"]) or not _id(data["a"]) or not _id(data["b"]) \
                or data["a"] == data["b"] or not _enum(*AB_SPLITS)(data["split"]) \
                or not _ab_numbers(data["numbers"]):
            bad("an A/B line")
        if data["purpose"] != (AB_PURPOSE if data["action"] == "ab_started" else None):  # its start under its own
            bad("an A/B line under another purpose")
        if (data["numbers"]["verdict"] == "running") != (data["action"] == "ab_started"):
            bad("an A/B line's verdict")
    elif etype == "dataset":  # 5.2 D6
        if not _dataset_ok(data):
            bad("a dataset line")
    elif etype == "looks":  # 5.2 DF-A fix round (M1)
        if (set(data) != {"run_id", "pin_hash", "looks"} or not _run_id(data["run_id"]) or not _sha(data["pin_hash"])
                or not _int(data["looks"], 1, loop_runner.MAX_LOOKS)):
            bad("a look count")
    elif etype == "archived":
        if not first:
            bad("an archive line that is not the first line")
        if set(data) - {"shadow_batches", "shadow_trees", "run_starts", "pin_looks", "looks_lines"} \
                != {"archives", "archived_count", "max_number"} \
                or not _batches_ok(data.get("shadow_batches", {})) or not _trees_ok(data.get("shadow_trees", {})) \
                or not _run_starts_ok(data.get("run_starts", {})) \
                or ("pin_looks" in data) != ("looks_lines" in data) or not _pin_looks_ok(data.get("pin_looks", {})) \
                or not _int(data.get("looks_lines", 0)) \
                or not isinstance(data["archives"], list) \
                or len(data["archives"]) > 10_000 or not _int(data["archived_count"]) \
                or not _int(data["max_number"], 0, MAX_NUMBER) or not all(
                    isinstance(a, dict) and set(a) == {"file", "count"} and isinstance(a["file"], str)
                    and ARCHIVE_RX.fullmatch(a["file"]) and _int(a["count"], 1) for a in data["archives"]) \
                or sum(a["count"] for a in data["archives"]) != data["archived_count"]:
            bad("an archive line")


def _count_or_nr(v) -> bool:
    return v == NOT_REPORTED or _int(v, 0, loops.MAX_DATASET_COUNT)


def _dataset_ok(v) -> bool:
    """5.2 D6: a dataset line's fields: hashes, the segment, a fixed reason (none for the first), the version number the
    eval scored (or none), the look count it starts at, the counts (or not reported) and whether a shadow was waiting."""
    if not isinstance(v, dict) or set(v) != set(DATASET_KEYS):
        return False
    seen = v["action"] == "seen"
    return _enum(*DATASET_ACTIONS)(v["action"]) and _sha(v["pin_hash"]) and _sha(v["new"]) \
        and (v["old"] is None if seen else (_sha(v["old"]) and v["old"] != v["new"])) \
        and _int(v["segment"], 1, 10 ** 6) and (v["segment"] == 1 or not seen) \
        and (v["reason"] is None if seen else _enum(*loops.DATASET_REASONS)(v["reason"])) \
        and _opt(lambda n: _int(n, 1, MAX_NUMBER))(v["version"]) and _int(v["looks_at"], 0, 10 ** 9) \
        and all(_count_or_nr(v[k]) for k in DATASET_COUNTS) and type(v["shadow_waiting"]) is bool \
        and (v["looks_carried"] == NOT_REPORTED if seen
             else (v["looks_carried"] == NOT_REPORTED) == (v["moved_from_unseen"] == NOT_REPORTED))


def dataset_hash(pin_hash: str, version: str) -> str:
    """5.2 D6: what the record keeps of a dataset version string: a salted sha256, never the string (a version may read
    like content: plan §11)."""
    return hashlib.sha256(f"{DATASET_SALT}\0{pin_hash}\0{version}".encode("utf-8")).hexdigest()


def _batches_ok(v) -> bool:
    """5.2 D3 fix round 7: an archive header's highest fresh batch used per grader pin hash."""
    return isinstance(v, dict) and len(v) <= 10_000 and all(
        isinstance(k, str) and _sha(k) and _int(b, 1, 100_000) for k, b in v.items())


# 5.2 FX1 (D9 E-M2): the archive header's run starts, one per run whose versions were archived, at most this many (the
# header is one line, under MAX_LINE_BYTES); past it the oldest timed runs fold into a count ("folded") and the time
# the newest of them started ("until"), which still numbers every later run the same. FX1 review 8: 200 longest run ids
# with their times stay under a third of a header line, leaving room for the archives list and the shadow fields.
MAX_ARCHIVED_RUNS = 200


def _pin_looks_ok(v) -> bool:
    """5.2 DF-A: an archive header's unseen-look count per grader pin (record_looks), as it was at the move."""
    return isinstance(v, dict) and len(v) <= 10_000 and all(
        isinstance(k, str) and _sha(k) and _int(n, 0, loop_runner.MAX_LOOKS) for k, n in v.items())


def _time_ok(t) -> bool:
    return isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t) and 0 <= t <= 1e12


def _run_starts_ok(v) -> bool:
    """5.2 FX1 (D9 E-M2): an archive header's run starts: {"runs": {run id: earliest proposed time, or None when none of
    its times is recorded}, "folded": n, "until": t or None}, so run ordinals stay the same after a run's entries leave
    the live file."""
    return isinstance(v, dict) and (not v or (
        set(v) == {"runs", "folded", "until"} and isinstance(v["runs"], dict) and len(v["runs"]) <= MAX_ARCHIVED_RUNS
        and all(isinstance(k, str) and _run_id(k) and (t is None or _time_ok(t)) for k, t in v["runs"].items())
        and _int(v["folded"], 0, 10 ** 9) and (v["until"] is None if v["folded"] == 0 else _time_ok(v["until"]))))


def _trees_ok(v) -> bool:
    """5.2 D3q (L3): an archive header's highest fresh batch used per shadow tree id (the days, not the pin)."""
    return isinstance(v, dict) and len(v) <= 10_000 and all(
        isinstance(k, str) and _commit(k) and _int(b, 1, 100_000) for k, b in v.items())


# --- the store (a fold of the lines) ----------------------------------------------------------------------------------------
@dataclass
class Store:
    entries: dict = field(default_factory=dict)  # id -> entry (with "appearances" and "created_seq")
    events: list = field(default_factory=list)  # (type, at, data), in file order: what compact() re-writes
    seq: int = 0
    last_hash: str = GENESIS
    archives: list = field(default_factory=list)  # [{file, count}]
    archived_count: int = 0
    archived_max_number: int = 0
    archived_batches: dict = field(default_factory=dict)  # 5.2 D3 fix round 7: pin hash -> the highest batch used
    archived_trees: dict = field(default_factory=dict)  # 5.2 D3q: shadow tree id -> the highest batch used
    archived_run_starts: dict = field(default_factory=dict)  # 5.2 FX1: the archived runs' starts (run_starts)
    active: str | None = None  # the active entry's id (None: not recorded)
    active_created: float | None = None  # the creation time of the run that made it active
    index: dict = field(default_factory=dict)  # (run id, number) -> entry id (a run's appearances; not the pruned ones)
    activated: set = field(default_factory=set)  # (run id, entry id) of every set-active line (fix round 5)
    hashes: list = field(default_factory=list)  # each line's sha256, in order (the head check, fix round 2)
    shadow: str | None = None  # 5.2 D3: the id in shadow now (one per repo), from the promotion lines
    shadow_results: dict = field(default_factory=dict)  # id -> its last shadow's numbers (SHADOW_KEYS; "running": now)
    promotions: list = field(default_factory=list)  # (at, action, id, the active id before): every move, in order
    # 5.2 D4: (run id, check index) -> the free check's line; advice id -> its line (with `at`, and `action` and
    # `action_at` once the user said what they did next)
    ceilings: dict = field(default_factory=dict)
    advice: dict = field(default_factory=dict)
    # 5.2 D5: the A/B running now (its id; one per repo) and every A/B's last line (id -> its data, with `at`)
    ab: str | None = None
    ab_results: dict = field(default_factory=dict)
    # 5.2 D6: grader pin hash -> its dataset segments, oldest first (each line's data, with `at`)
    datasets: dict = field(default_factory=dict)
    # 5.2 DF-A (security 1): grader pin hash -> the unseen looks this record proves were taken under it (record_looks);
    # `looks_skip`: lines after an archive header that its `pin_looks` already counts (compact), so none counts twice
    pin_looks: dict = field(default_factory=dict)
    looks_skip: int = 0
    looks_pins: dict = field(default_factory=dict)  # (run id, number) -> its appearance's pin hash (for state changes)

    def max_number(self) -> int:
        return self.next_number() - 1

    def next_number(self) -> int:
        """One number per version per repo, from D1 on: past every number any appearance ever had (archived ones too)."""
        numbers = [a["number"] for e in self.entries.values() for a in e["appearances"]]
        return max([self.archived_max_number, *numbers]) + 1

    def appearance(self, run_id: str, number: int) -> tuple[dict, dict] | None:
        e = self.entries.get(self.index.get((run_id, number)))
        if e is None:
            return None
        a = next((a for a in e["appearances"] if a["run_id"] == run_id and a["number"] == number), None)
        return (e, a) if a is not None else None

    def same_rules(self) -> list[dict]:
        """One tree under several ids (a start made from the approved version, or a repeat): one group per tree."""
        groups: dict[str, list[str]] = {}
        for e in self.entries.values():
            if e["rules_id"]:
                groups.setdefault(e["rules_id"], []).append(e["id"])
        return [{"rules_id": r, "ids": ids} for r, ids in groups.items() if len(ids) > 1]


def _count_looks(store: Store, etype: str, data: Mapping) -> None:
    """5.2 DF-A (security 1): one line's part in the record's unseen-look count per grader pin (record_looks). A
    version's `unseen_looks` is the pin's whole count when its card was made (earlier runs and A/Bs included), so it
    raises the count to at least that; an ended A/B on the unseen split adds its own looks (its end line carries them;
    a run and an A/B never overlap on one repo, so a card never already holds an A/B that ends after it). Fix round M1: a
    `looks` line, written ahead of each unseen scoring, carries the pin's whole count then, so looks with no card (the
    setup's, turned-down tries', a run that stops after its setup) are in the record too. Each line only
    raises a lower bound, so the result never says more looks than were taken."""
    if etype == "appearance.added":  # (mapped even on a skipped line: a later state change names it)
        ap = data["appearance"]
        if ap.get("run_id") != NOT_RECORDED and isinstance(ap.get("pin_hash"), str) and ap["pin_hash"] != NOT_RECORDED:
            store.looks_pins[(ap["run_id"], ap["number"])] = ap["pin_hash"]
    if store.looks_skip > 0:
        store.looks_skip -= 1
        return
    looks, pin = None, None
    if etype == "appearance.added":
        pin, looks = data["appearance"].get("pin_hash"), data["appearance"].get("unseen_looks")
    elif etype == "state.changed" and data["appearance"] is not None:
        pin = store.looks_pins.get((data["run_id"], data["number"]))
        looks = data["appearance"].get("unseen_looks")
    elif etype == "looks":  # 5.2 DF-A fix round (M1): written ahead of each unseen scoring, card or not
        pin, looks = data["pin_hash"], data["looks"]
    elif etype == "ab" and data["action"] != "ab_started" and data["split"] == "holdout":
        pin = data["numbers"]["pin_hash"]
        looks = store.pin_looks.get(pin, 0) + int(data["numbers"]["looks"])
    if not isinstance(pin, str) or pin == NOT_RECORDED or type(looks) is not int:
        return
    store.pin_looks[pin] = min(loop_runner.MAX_LOOKS, max(store.pin_looks.get(pin, 0), looks))


def record_looks(store: Store | None, pin_hash: str) -> int:
    """5.2 DF-A (security 1): the unseen looks the record proves were taken under `pin_hash` (0: none recorded, or no
    record). The wiring's count for a repo and pin is never below it, so a lost or damaged state file can't start the
    cap again at 0."""
    if store is None or not isinstance(pin_hash, str):
        return 0
    return int(store.pin_looks.get(pin_hash, 0))


def _apply(store: Store, etype: str, at: float, data: Mapping) -> None:
    _count_looks(store, etype, data)
    if etype == "looks":  # 5.2 DF-A fix round (M1): only the count (no entry id: never archived)
        return
    if etype == "archived":
        store.archives = [dict(a) for a in data["archives"]]
        store.archived_count = data["archived_count"]
        store.archived_max_number = data["max_number"]
        store.archived_batches = dict(data.get("shadow_batches", {}))
        store.archived_trees = dict(data.get("shadow_trees", {}))
        store.archived_run_starts = dict(data.get("run_starts", {}))
        store.pin_looks = dict(data.get("pin_looks", {}))  # 5.2 DF-A: the count as it was at the move,
        store.looks_skip = int(data.get("looks_lines", 0))  # with the kept lines after it already in it
        return
    if etype == "ceiling.scored":  # 5.2 D4: once per (run, check)
        key = (data["run_id"], data["check"])
        if key in store.ceilings:
            raise LineageError("A lineage line is not valid (a free check recorded twice).")
        store.ceilings[key] = {**json.loads(json.dumps(data)), "at": at}
        return
    if etype == "advice.shown":  # once per id (the same advice again is the same id: never written twice)
        if data["advice_id"] in store.advice:
            raise LineageError("A lineage line is not valid (a piece of advice recorded twice).")
        store.advice[data["advice_id"]] = {**json.loads(json.dumps(data)), "at": at, "action": None, "action_at": None}
        return
    if etype == "next_action":  # linked to advice recorded before it, of the same run; one per advice
        shown = store.advice.get(data["advice_id"])
        if shown is None or shown["run_id"] != data["run_id"] or shown["action"] is not None:
            raise LineageError("A lineage line is not valid (a next action for unknown or answered advice).")
        shown["action"], shown["action_at"] = data["action"], at
        return
    if etype == "ab":  # 5.2 D5: one at a time; an end only for the A/B that runs, with its versions and split
        known = store.ab_results.get(data["ab_id"])
        if data["action"] == "ab_started":
            if store.ab is not None or known is not None:
                raise LineageError("A lineage line is not valid (an A/B started while one runs, or started twice).")
            store.ab = data["ab_id"]
        else:
            if store.ab != data["ab_id"] or known is None \
                    or any(known[k] != data[k] for k in ("a", "b", "split")) \
                    or known["numbers"]["pin_hash"] != data["numbers"]["pin_hash"]:
                raise LineageError("A lineage line is not valid (an A/B end that is not the running one's).")
            store.ab = None
        store.ab_results[data["ab_id"]] = {**json.loads(json.dumps(data)), "at": at}
        return
    if etype == "dataset":  # 5.2 D6: segments in order per pin; a change only from the pin's version now
        known = store.datasets.get(data["pin_hash"], [])
        last = known[-1] if known else None
        if (data["action"] == "seen") != (last is None) \
                or (last is not None and (data["old"] != last["new"] or data["segment"] != last["segment"] + 1)):
            raise LineageError("A lineage line is not valid (a dataset change out of order).")
        store.datasets[data["pin_hash"]] = [*known, {**json.loads(json.dumps(data)), "at": at}][-10_000:]
        return
    if etype == "entry.created":
        if data["id"] in store.entries:
            raise LineageError("A lineage line is not valid (an entry created twice).")
        store.entries[data["id"]] = {**json.loads(json.dumps(data)), "appearances": [], "created_seq": store.seq,
                                     "created_at": at}
        if data["state"] == "active":
            store.active = data["id"]
        return
    entry = store.entries.get(data["id"])
    if entry is None:
        raise LineageError("A lineage line is not valid (an event for an unknown entry).")
    if etype == "promotion":
        _apply_promotion(store, entry, at, data)
        return
    if etype == "appearance.added":
        ap = json.loads(json.dumps(data["appearance"]))
        if ap["run_id"] != NOT_RECORDED and store.appearance(ap["run_id"], ap["number"]) is not None:
            raise LineageError("A lineage line is not valid (one run's version added twice).")
        entry["appearances"] = (entry["appearances"] + [ap])[-MAX_APPEARANCES:]
        if ap["run_id"] != NOT_RECORDED:
            store.index[(ap["run_id"], ap["number"])] = entry["id"]
        return
    # state.changed
    entry["state"], entry["decision"], entry["was_active"] = data["state"], data["decision"], data["was_active"]
    if data["appearance"] is not None:
        found = store.appearance(data["run_id"], data["number"])
        if found is None or found[0] is not entry:
            raise LineageError("A lineage line is not valid (a change for an unknown appearance).")
        found[1].update(json.loads(json.dumps(data["appearance"])))
    if data["state"] == "active":
        store.active, store.active_created = entry["id"], data["active_created"]
        if data["run_id"] is not None:
            store.activated.add((data["run_id"], entry["id"]))
    elif store.active == entry["id"]:
        store.active = None


def _apply_promotion(store: Store, entry: dict, at: float, data: Mapping) -> None:
    """5.2 D3: one promotion move. A shadow puts its version in `shadow` and its end back to `approved` (with the
    result kept); a go-live or a revert makes the version `active` (was_active) and the one before it `retired` (still
    was_active: restorable). The wiring checks every move before it writes the line; the fold only replays it."""
    action = data["action"]
    store.promotions.append((at, action, entry["id"], store.active))
    if action == "shadow_started":
        entry["state"], store.shadow = "shadow", entry["id"]
        store.shadow_results[entry["id"]] = json.loads(json.dumps(data["shadow"]))
        return
    if action == "shadow_ended":
        if entry["state"] == "shadow":
            entry["state"] = "approved"
        if store.shadow == entry["id"]:
            store.shadow = None
        store.shadow_results[entry["id"]] = json.loads(json.dumps(data["shadow"]))
        return
    old = store.active
    entry["state"], entry["was_active"] = "active", True
    store.active, store.active_created = entry["id"], None
    if store.shadow == entry["id"]:
        store.shadow = None
    if old is not None and old != entry["id"] and old in store.entries:
        store.entries[old]["state"], store.entries[old]["was_active"] = "retired", True


def fold(raw: bytes) -> Store:
    """A lineage file's bytes -> its Store. Refuses (LineageError) a file over MAX_FILE_BYTES, a line that is not one
    canonical JSON object of the known shape, a seq out of order, a broken sha256 chain or a last line with no newline (a
    write cut short): the whole file, never a guess."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_FILE_BYTES:
        raise LineageError("The lineage file is too big.")
    store = Store()
    if not raw:
        return store
    if not raw.endswith(b"\n"):
        raise LineageError("The lineage file ends in the middle of a line.")
    for line in raw[:-1].split(b"\n"):
        if not line or len(line) > MAX_LINE_BYTES:
            raise LineageError("A lineage line is empty or too long.")
        try:
            doc = json.loads(line.decode("ascii"), parse_constant=_no_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise LineageError("A lineage line is not JSON.") from None
        if not isinstance(doc, dict) or set(doc) != {"at", "data", "prev", "seq", "type"}:
            raise LineageError("A lineage line is not of the known shape.")
        if canonical(doc) != line:
            raise LineageError("A lineage line is not in its canonical form.")
        if doc["seq"] != store.seq + 1 or type(doc["seq"]) is not int:
            raise LineageError("A lineage line is out of order.")
        if doc["prev"] != store.last_hash:
            raise LineageError("The lineage file's hash chain is broken.")
        if not _num(doc["at"]):
            raise LineageError("A lineage line has no time.")
        _check_event(doc["type"], doc["data"], first=doc["seq"] == 1)
        store.seq = doc["seq"]
        _apply(store, doc["type"], float(doc["at"]), doc["data"])
        store.events.append((doc["type"], float(doc["at"]), doc["data"]))
        store.last_hash = chain_hash(line)
        store.hashes.append(store.last_hash)
    return store


def shadow_batches(store: Store, pin_hash: str, tree: str | None = None,
                   tree_of: Callable[[str], str | None] | None = None) -> set[int]:
    """5.2 D3: the fresh batches a shadow already used (from the shadow_started lines), so no batch is ever scored twice.
    A line of an archived entry goes with it, so the archive header keeps the highest batch used (fix round 7): it
    counts as used too, and the next batch is always past it.

    5.2 D3q (L3): the batches are keyed on the days, not the pin: a line with `tree` counts when it names `tree` (the git
    tree id of immutable/shadow/ at the pin now), so a re-pin that leaves the days unchanged keeps them, and new days
    start at batch 1. A line from before D3q has only its pin_hash: it counts when `tree_of(its pin_hash)` (that pin's
    shadow tree, read from git) is `tree`, and when that can't be read, when its pin_hash is `pin_hash` (the pin now).
    The archive header's per-pin batches are read the same way. With no `tree` (a caller from before D3q) every line
    is keyed on its pin_hash, as before."""
    looked: dict = {}

    def old_counts(key: str) -> bool:
        if tree is None:
            return key == pin_hash
        if key not in looked:
            looked[key] = tree_of(key) if tree_of is not None else None
        return looked[key] == tree if looked[key] is not None else key == pin_hash

    def counts(numbers: Mapping) -> bool:
        if "tree" in numbers and tree is not None:
            return numbers["tree"] == tree
        return old_counts(numbers["pin_hash"])

    used = {data["shadow"]["batch"] for etype, _at, data in store.events
            if etype == "promotion" and data["action"] == "shadow_started" and counts(data["shadow"])}
    used |= {b for key, b in store.archived_batches.items() if old_counts(key)}
    if tree is not None and tree in store.archived_trees:
        used.add(store.archived_trees[tree])
    return used


def split_torn(raw: bytes) -> tuple[bytes, bool]:
    """(the bytes up to the last whole line, whether a torn tail was taken off): a final segment with no newline, or a
    run of zero bytes at the end (NTFS can leave a zero-filled tail after a power loss). Only the end: a break anywhere
    earlier is left for fold() to refuse (fix round 4)."""
    body = bytes(raw).rstrip(b"\x00")
    torn = len(body) != len(raw)
    if body and not body.endswith(b"\n"):
        body = body[:body.rfind(b"\n") + 1]
        torn = True
    return body, torn


def _no_constant(_name):
    raise ValueError("NaN or Infinity")


def to_append(store: Store, events: list[tuple]) -> tuple[bytes, int, str]:
    """The bytes that append `events` to the store's file, and the seq and hash the store has once they are written."""
    return encode_events(events, store.seq, store.last_hash)


def advance(store: Store, events: list[tuple], seq: int, last_hash: str) -> None:
    """The store after a successful append of `events` (to_append's seq and hash)."""
    prev = store.last_hash
    for etype, at, data in events:
        store.seq += 1  # as fold: an entry's created_seq is its line's seq
        _apply(store, etype, at, data)
        store.events.append((etype, at, data))
        prev = chain_hash(line_bytes(store.seq, prev, etype, at, data))
        store.hashes.append(prev)
    if store.seq != seq or prev != last_hash:
        raise LineageError("The appended lines are out of step with the store.")
    store.last_hash = last_hash


# --- the live sync (one run's runner record -> events) -----------------------------------------------------------------------
def _gate_view(lines: Iterable[Mapping]) -> list[dict]:
    """The gate verdicts and numbers of a version's lines: no reason (it may quote an export error or a check name)."""
    out = []
    for g in list(lines)[-24:]:
        nums = g.get("numbers")
        clean = None
        if isinstance(nums, Mapping):
            known = [(k, v) for k, v in nums.items() if k in GATE_NUMBER_KEYS and k != OTHER and _num(v)]
            clean = dict(known[:23])
            if len(nums) - len(clean):
                clean[OTHER] = len(nums) - len(clean)  # how many numbers were left out, never their names
        out.append({"gate": g["gate"] if g.get("gate") in GATE_NAMES else OTHER, "passed": g.get("passed") is True,
                    "code": g["code"] if g.get("code") in GATE_CODES else OTHER, "numbers": clean})
    return out


def _times(state: Mapping) -> dict[tuple[str, int], float]:
    """(what, version) -> the feed's time: "proposed", "approved" or "rejected" (the feed keeps 200: may be cut)."""
    out: dict = {}
    for item in state.get("feed") or []:
        v = (item.get("details") or {}).get("version")
        text = item.get("text") or ""
        if type(v) is not int or not _num(item.get("at")):
            continue
        what = "proposed" if text.startswith("Proposed version") else "approved" if text.startswith("You approved") \
            else "rejected" if "turned down by you" in text else None
        if what:
            out.setdefault((what, v), float(item["at"]))
    return out


def _decided_at(state: Mapping, number: int, status: str, times: Mapping, now: float | None) -> float | None:
    if status in ("approved",):
        return times.get(("approved", number), now)
    if status in ("rejected", "dropped"):
        return times.get(("rejected", number), now)
    if status in ("turned_down", "not_picked", "crashed", "superseded"):
        return now
    return None


def appearance_of(meta: Mapping, state: Mapping, number: int, *, lv_id: str | None, now: float | None,
                  migrated: bool = False) -> dict:
    """One version's appearance in one run, from the run's meta and runner record (numbers, hashes, labels only)."""
    versions = state["versions"]
    v = versions[str(number)]
    run = state["run"]
    parent = versions.get(str(v["parent"])) if v["parent"] is not None else None
    times = _times(state)
    card = next((c for c in reversed(state.get("cards") or []) if c.get("version") == number), None)
    proposed = times.get(("proposed", number))
    if proposed is None:
        proposed = (NOT_RECORDED if v["status"] != "start" else float(run["started_at"])) if migrated else (
            float(run["started_at"]) if v["status"] == "start" else now)
    decided = _decided_at(state, number, v["status"], times, None if migrated else now)
    loop_sha = meta.get("loop_sha")
    return {
        "run_id": run["run_id"], "number": int(number), "iteration": int(v["iteration"]), "status": v["status"],
        "parent_id": version_id(parent["commit"], parent["tree_hash"]) if parent else None,
        "scores": {s: (float(v["scores"][s]) if v["scores"].get(s) is not None else None) for s in SPLITS},
        "judgement": dict(v["judgement"]) if v.get("judgement") else None,
        "gates": _gate_view(v.get("lines") or []),
        "cost_usd": float(v["cost"]), "unseen_looks": int(card["looks"]) if card is not None else None,
        "seeds": {"eval": NOT_RECORDED, "start_id": version_id(run["start"]["commit"], run["start"]["tree_hash"]),
                  "writer": WRITER_SEED},
        "loop_version_id": lv_id, "pin_hash": run["pin_hash"],
        "loop_sha": loop_sha if isinstance(loop_sha, str) and SHA256.fullmatch(loop_sha) else None,
        "proposed_at": proposed, "decided_at": decided, "sim": sim_of(v),
    }


def kind_of(v: Mapping) -> dict | None:
    """5.2 D2: a runner version's try kind as the entry keeps it (None: a start version, or saved before D2)."""
    sim = v.get("sim")
    if not isinstance(sim, Mapping) or sim.get("claimed") is None:
        return None
    shape = sim.get("shape")
    return {"claimed": sim["claimed"], "derived": sim.get("derived"), "mismatch": sim.get("mismatch"),
            "shape": {k: int(shape[k]) for k in loop_gates.SHAPE_KEYS} if isinstance(shape, Mapping) else None}


def sim_of(v: Mapping) -> dict | None:
    """5.2 D2: a runner version's SIM numbers as an appearance keeps them: the COUNT of its target slices (never their
    names) and its check label (None: saved before D2)."""
    sim = v.get("sim")
    if not isinstance(sim, Mapping):
        return None
    targets = sim.get("targets")
    return {"targets": len(targets) if isinstance(targets, list) else None, "check_label": sim.get("check_label")}


def _made_from(entries: Mapping[str, Mapping], vid: str, tree_hash: str | None) -> str:
    """The entry a start built by _make_start came from: the same tree under another id, one that was active first,
    then one first seen in a run (not only in the versions list), then the oldest."""
    same = [e for e in entries.values() if tree_hash and e["rules_id"] == tree_hash and e["id"] != vid]
    if not same:
        return NOT_RECORDED
    same.sort(key=lambda e: (e["was_active"] is not True, e["source"] == "versions_list", e.get("created_seq", 0)))
    return same[0]["id"]


def _merge_state(current: str, new: str) -> str:
    return new if STATE_RANK[new] > STATE_RANK[current] else current


def _mapped(state: Mapping, v: Mapping, target: str | None, legacy: bool = False) -> tuple[str, str | None, bool]:
    """(the state, the decision, was_active) a runner version stands for: a candidate of a stopped run is rejected
    (`stopped`, fix round 6). 5.2 D3: an approved version is `approved` and never was active (approval no longer goes
    live: a go-live line does that). `legacy` (the one-time migration of records made before D3, when an approval moved
    the active version): an approved version was active (fix round 8) and is `approved` while it is the run's active
    version, `retired` once another one is (the active rule does the rest)."""
    mapped, decision = STATE_OF[v["status"]]
    if v["status"] == "candidate" and state.get("phase") == "stopped":
        return "rejected", "stopped", False
    if v["status"] == "approved" and not legacy:
        return "approved", decision, False
    if v["status"] == "approved":
        vid = version_id(v["commit"], v["tree_hash"])
        return ("approved" if vid == target else "retired"), decision, True
    return mapped, decision, False


def _compare(ap: Mapping, fresh: Mapping) -> dict:
    """The appearance fields that differ from the record (decided_at only follows a status change: it may be `now`)."""
    return {k: fresh[k] for k in APPEARANCE_UPDATE if k != "decided_at" and ap.get(k) != fresh[k]}


def plan_sync(store: Store, meta: Mapping, state: Mapping, now: float, *, source: str = "run") -> list[tuple]:
    """The events (type, at, data) that bring `store` up to one run's record. Idempotent: an empty list once in step.

    - a version not seen in this run yet: `entry.created` (a new id) and `appearance.added` (one id seen in two runs is
      one entry with two appearances; the entry's state then takes the more decided one);
    - any appearance field that changed since the last line (the status, scores, cost, gates, judgement, looks):
      `state.changed` with the appearance's numbers at that moment;
    - 5.2 D3: never the active version. An approval is `approved`; only a go-live or revert line (the wiring's, after
      Hello) makes a version active. D1's rule (the runner's `active` after an approval became `active`) is kept for
      the one-time migration of older records only."""
    run = state["run"]
    run_id = run["run_id"]
    lv_id = meta.get("loop_version_id") if isinstance(meta.get("loop_version_id"), str) \
        and LV_RX.fullmatch(meta["loop_version_id"]) else None
    events: list[tuple] = []
    if not _dirty(store, meta, state):
        return events
    work = copy.deepcopy(store)

    def emit(etype: str, data: dict) -> None:
        nonlocal work
        _apply_checked(work, etype, now, data)
        events.append((etype, now, data))

    target = _active_target(meta, state)
    target_id = target[0] if target else None
    for key in sorted(state["versions"], key=int):
        v = state["versions"][key]
        number = int(key)
        vid = version_id(v["commit"], v["tree_hash"])
        found = work.appearance(run_id, number)
        mapped, decision, was = _mapped(state, v, target_id)
        if found is None:
            ap = appearance_of(meta, state, number, lv_id=lv_id, now=now)
            entry = work.entries.get(vid)
            if entry is None:
                diff = (meta.get("diffs") or {}).get(v["commit"])
                start_made = v["status"] == "start" and meta.get("start_commit") == v["commit"]
                emit("entry.created", {
                    "id": vid, "commit": v["commit"], "tree_hash": v["tree_hash"], "rules_id": v["tree_hash"],
                    "made_from": _made_from(work.entries, vid, v["tree_hash"]) if start_made else None,
                    "parent_id": ap["parent_id"], "source": source, "state": mapped,
                    "decision": decision, "was_active": was,
                    "edit": None if v["status"] == "start" else (
                        {k: int(diff[k]) for k in ("files", "added", "removed")} if _edit_like(diff) else NOT_RECORDED),
                    "first_seen": ap["proposed_at"] if ap["proposed_at"] != NOT_RECORDED else None,
                    "kind": kind_of(v)})
            elif _merge_state(entry["state"], mapped) != entry["state"] or (was and entry["was_active"] is not True):
                emit("state.changed", {"id": vid, "state": _merge_state(entry["state"], mapped),
                                       "decision": decision, "was_active": entry["was_active"] is True or was,
                                       "run_id": None, "number": None, "appearance": None, "active_created": None})
            emit("appearance.added", {"id": vid, "appearance": ap})
            continue
        entry, ap = found
        fresh = appearance_of(meta, state, number, lv_id=lv_id, now=now)
        changed = _compare(ap, fresh)
        new_state = _merge_state(entry["state"], mapped)
        if changed or new_state != entry["state"] or (was and entry["was_active"] is not True):
            if "status" in changed:
                changed["decided_at"] = fresh["decided_at"]
            emit("state.changed", {"id": vid, "state": new_state,
                                   "decision": decision if new_state == mapped else entry["decision"],
                                   "was_active": entry["was_active"] is True or was, "run_id": run_id,
                                   "number": number, "appearance": changed,
                                   "active_created": work.active_created if new_state == "active" else None})
    return events


def plan_outer(store: Store, run_id: str, pin_hash: str, ceilings: Iterable[Mapping], advice: Iterable[Mapping],
               now: float) -> list[tuple]:
    """5.2 D4: the outer loop's lines that bring `store` up to one run: each free check's result not recorded yet (once per
    run and check), and each piece of advice whose id is new (once per change: the same sentence with the same numbers
    is the same id, so neither a poll, a save nor a refold after a restart writes it again). Numbers and fixed labels only:
    never a check's name, never the advice's text (the sentence key says it)."""
    events: list[tuple] = []
    for c in ceilings:
        if (run_id, c["check"]) not in store.ceilings:
            events.append(("ceiling.scored", now, {"run_id": run_id, "pin_hash": pin_hash, "check": int(c["check"]),
                                                   "status": c["status"], "score": c["score"],
                                                   "item_mean": c["item_mean"]}))
    for a in advice:
        if a["id"] not in store.advice:
            events.append(("advice.shown", now, {"advice_id": a["id"], "run_id": run_id, "sentence": a["sentence"],
                                                 "numbers": dict(a["numbers"]), "moves": list(a["moves"])}))
    for etype, _at, data in events:  # every line is checked as the fold will check it (a bad one is never written)
        _check_event(etype, data, first=False)
    return events


def ab_view(store: Store, limit: int = 20) -> dict:
    """5.2 D5: the repo's A/B record as the answers serve it: the running one's id (None) and the newest `limit` lines'
    data (versions by id, the split, the numbers), newest first. Numbers, hashes and fixed labels only."""
    rows = sorted(store.ab_results.values(), key=lambda r: r["at"], reverse=True)[:limit]
    return {"running": store.ab, "results": [{k: json.loads(json.dumps(r[k])) for k in
                                              ("ab_id", "action", "a", "b", "split", "numbers", "at")} for r in rows]}


def dataset_view(store: Store | None, pin_hash: str, total_looks: int) -> dict:
    """5.2 D6: one grader pin's dataset segments as the answers serve them, with the looks per segment: each closed
    segment's from where it starts to where the next starts, the current one's from its start to `total_looks` (the
    pin's unseen looks now). No segment recorded: the current looks are all of them. Counts and fixed labels only."""
    rows = list(store.datasets.get(pin_hash, [])) if store is not None else []
    total = max(0, int(total_looks))
    segments = []
    for i, row in enumerate(rows):
        end = rows[i + 1]["looks_at"] if i + 1 < len(rows) else total
        segments.append({"segment": row["segment"], "action": row["action"], "reason": row["reason"],
                         "version": row["version"], "at": row["at"], "looks": max(0, end - row["looks_at"]),
                         **{k: row[k] for k in DATASET_COUNTS}, "shadow_waiting": row["shadow_waiting"]})
    looks = segments[-1]["looks"] if segments else total
    return {"segment": segments[-1]["segment"] if segments else None, "looks": looks, "segments": segments[-200:]}


def hygiene_view(store: Store | None, pin_hash: str, total_looks: int, n_unseen: int,
                 limits: tuple[int, int] | None, noun_plural: str, readable: bool = True) -> dict:
    """5.2 D6: the loop page's look warning for one grader pin: the fixed state (loop_gates.LOOK_STATES) with its numbers,
    the one summary line (none at ok), and the dataset segments (detail level). The looks are the current dataset
    version's (dataset_view). `readable` False: the history can't be read, so no segment is known (said so)."""
    seen = dataset_view(store, pin_hash, total_looks)
    warn_at, fresh_at = loop_gates.look_limits(n_unseen, limits)
    looks = seen["looks"]
    state = loop_gates.look_state(looks, warn_at, fresh_at)
    # 5.2 DF-A (plain words 1, 6): how often the unseen items were scored (never "N looks at M days"), and no "re-pin"
    head = f"The {n_unseen} unseen {noun_plural} have been scored {'once' if looks == 1 else f'{looks} times'}"
    line = None
    if state == "warn":
        line = f"{head}: results are starting to fit them."
    elif state == "fresh_set_needed":
        line = f"{head}: results are starting to fit them. A fresh set of unseen {noun_plural} is needed."
    # 5.2 FX1: the hard cap counts every look under the pin (the unseen items live in its immutable/: a fresh set is a
    # re-pin), so it can be reached while the segment's own count is lower; used up: not one more unseen look fits
    pin_looks = max(0, int(total_looks))
    used_up = not loop_gates.unseen_room(pin_looks, 1, fresh_at)
    return {"state": state, "looks": looks, "unseen": n_unseen, "warn_at": warn_at, "fresh_at": fresh_at,
            "overridden": limits is not None, "line": line, "readable": readable,
            "pin_looks": pin_looks, "cap": fresh_at, "used_up": used_up,
            "room": max(0, int(fresh_at) - int(pin_looks)),  # FX1 review 10: the looks left (a launch needs 2R of them)
            "used_up_line": loop_gates.used_up_words(noun_plural) if used_up else None, **seen}


def outer_view(store: Store, run_id: str | None = None) -> dict:
    """5.2 D4: the outer loop's record as the answers serve it (one run's, or the repo's): the free checks' results and
    every piece of advice with what the user did next (None: not said), oldest first. Numbers and fixed labels only."""
    ceilings = [{k: c[k] for k in ("run_id", "check", "status", "score", "item_mean", "at")}
                for c in store.ceilings.values() if run_id is None or c["run_id"] == run_id]
    advice = [{"advice_id": a["advice_id"], "run_id": a["run_id"], "sentence": a["sentence"],
               "numbers": dict(a["numbers"]), "moves": list(a["moves"]), "at": a["at"], "action": a["action"],
               "action_at": a["action_at"]}
              for a in store.advice.values() if run_id is None or a["run_id"] == run_id]
    return {"ceilings": ceilings, "advice": advice}


def _set_active(work: Store, emit, target: str, run_id: str | None, created: float | None) -> None:
    old = work.active
    emit("state.changed", {"id": target, "state": "active", "decision": work.entries[target]["decision"],
                           "was_active": True, "run_id": run_id, "number": None, "appearance": None,
                           "active_created": created})
    if old is not None and old != target and old in work.entries:
        emit("state.changed", {"id": old, "state": "retired", "decision": work.entries[old]["decision"],
                               "was_active": True, "run_id": None, "number": None, "appearance": None,
                               "active_created": None})


def _active_target(meta: Mapping, state: Mapping) -> tuple[str, float] | None:
    """(the id the active rule names, the run's creation time), or None when the run holds no approved version."""
    if not any(v["status"] == "approved" for v in state["versions"].values()):
        return None
    act = state["versions"].get(str(state["active"]))
    if act is None:
        return None
    return version_id(act["commit"], act["tree_hash"]), float(meta.get("created_wall") or state["run"]["started_at"])


def _dirty(store: Store, meta: Mapping, state: Mapping) -> bool:
    run_id = state["run"]["run_id"]
    target = _active_target(meta, state)
    target_id = target[0] if target else None
    for key, v in state["versions"].items():
        found = store.appearance(run_id, int(key))
        if found is None:
            return True
        entry, ap = found
        mapped, _decision, was = _mapped(state, v, target_id)
        if _merge_state(entry["state"], mapped) != entry["state"] or (was and entry["was_active"] is not True):
            return True
        if _compare(ap, appearance_of(meta, state, int(key), lv_id=ap["loop_version_id"], now=0.0)):
            return True
    return False


def _edit_like(diff) -> bool:
    return isinstance(diff, Mapping) and all(_int(diff.get(k)) for k in ("files", "added", "removed"))


def _apply_checked(store: Store, etype: str, at: float, data: Mapping) -> None:
    _check_event(etype, data, first=store.seq == 0)
    store.seq += 1
    _apply(store, etype, at, data)
    store.events.append((etype, at, data))


# --- the migration (DX (b): from a copy, once) -------------------------------------------------------------------------------
def migrate(doc: Mapping, now: float, driver_shas: Mapping[str, str] | None = None,
            load_runner=None) -> tuple[dict[str, list[tuple]], Counter]:
    """The `loops` part of launches.json -> ({repo id: events}, the report's counts, numbers only). Pure: no git, no
    files. The per-repo versions list first (start and approved versions: those of pruned runs become entries with their
    number, commit and tree only, so a start made from one still finds it), then each kept run oldest first (through
    the strict loader `load_runner(record) -> state`; a run it refuses is counted, not guessed). Fields never recorded
    are "not_recorded"; an appearance whose loop-version fields are not all known gets loop_version_id null (driver.md's
    hash comes from `driver_shas`, run id -> hash). Active: the newest kept run with an approved version names the
    runner's active (the last SetActive); with none, active is not recorded (counted). Never the ref, never
    meta.mirror_target."""
    driver_shas = driver_shas or {}
    report: Counter = Counter()
    stores: dict[str, Store] = {}
    events: dict[str, list[tuple]] = {}

    def store_of(repo: str) -> Store:
        return stores.setdefault(repo, Store())

    def emit(repo: str, etype: str, data: dict) -> None:
        _apply_checked(store_of(repo), etype, now, data)
        events.setdefault(repo, []).append((etype, now, data))

    # the kept runs, through the strict loader, oldest first
    runs = [r for r in (doc.get("runs") or []) if isinstance(r, Mapping)] if isinstance(doc.get("runs"), list) else []
    runs.sort(key=lambda r: float(r["created_wall"]) if _num(r.get("created_wall")) else 0.0)
    loaded = []
    for item in runs:
        report["runs read"] += 1
        meta = {k: v for k, v in item.items() if k not in ("runner", "children")}
        try:
            state = load_runner(item.get("runner")) if load_runner else item.get("runner")
        except Exception:  # noqa: BLE001 - the strict loader's refusal, whatever it raises
            state = None
        if not isinstance(state, Mapping) or file_stem(meta.get("repo_id")) is None:
            report["runs refused by the strict loader"] += 1
            continue
        loaded.append((meta["repo_id"], meta, state))
    in_runs = {(repo, version_id(v["commit"], v["tree_hash"]))
               for repo, _meta, state in loaded for v in state["versions"].values()}
    # 1. the versions list: entries of pruned runs (number, commit and tree only)
    versions = doc.get("versions") if isinstance(doc.get("versions"), Mapping) else {}
    for repo, known in versions.items():
        if file_stem(repo) is None or not isinstance(known, list):
            continue
        for v in known:
            if not isinstance(v, Mapping) or not _int(v.get("number"), 1, MAX_NUMBER) or not _commit(v.get("commit")) \
                    or not _sha(v.get("tree_hash")):
                report["versions-list rows refused"] += 1
                continue
            vid = version_id(v["commit"], v["tree_hash"])
            if (repo, vid) in in_runs or vid in store_of(repo).entries:
                continue
            emit(repo, "entry.created", {
                "id": vid, "commit": v["commit"], "tree_hash": v["tree_hash"], "rules_id": v["tree_hash"],
                "made_from": NOT_RECORDED, "parent_id": NOT_RECORDED, "source": "versions_list", "state": "retired",
                "decision": NOT_RECORDED, "was_active": NOT_RECORDED, "edit": NOT_RECORDED,
                "first_seen": NOT_RECORDED, "kind": None})
            emit(repo, "appearance.added", {"id": vid, "appearance": {
                "run_id": NOT_RECORDED, "number": v["number"], "iteration": NOT_RECORDED, "status": NOT_RECORDED,
                "parent_id": NOT_RECORDED, "scores": NOT_RECORDED, "judgement": NOT_RECORDED, "gates": NOT_RECORDED,
                "cost_usd": NOT_RECORDED, "unseen_looks": NOT_RECORDED, "seeds": NOT_RECORDED,
                "loop_version_id": None, "pin_hash": NOT_RECORDED, "loop_sha": NOT_RECORDED,
                "proposed_at": NOT_RECORDED, "decided_at": None, "sim": None}})
            report["entries from pruned runs (number, commit, tree only)"] += 1
    # 2. each kept run, oldest first
    for repo, meta, state in loaded:
        s = store_of(repo)
        run = state["run"]
        lv = loop_version_id(lv_fields(meta, run, driver_shas.get(run["run_id"])))
        for key in sorted(state["versions"], key=int):
            v = state["versions"][key]
            number = int(key)
            vid = version_id(v["commit"], v["tree_hash"])
            ap = appearance_of(meta, state, number, lv_id=lv, now=None, migrated=True)
            found = _active_target(meta, state)
            target, decision, was_active = _mapped(state, v, found[0] if found else None, legacy=True)
            entry = s.entries.get(vid)
            if entry is None:
                diff = (meta.get("diffs") or {}).get(v["commit"])
                start_made = v["status"] == "start" and meta.get("start_commit") == v["commit"]
                emit(repo, "entry.created", {
                    "id": vid, "commit": v["commit"], "tree_hash": v["tree_hash"], "rules_id": v["tree_hash"],
                    "made_from": _made_from(s.entries, vid, v["tree_hash"]) if start_made else None,
                    "parent_id": ap["parent_id"], "source": "migrated_run", "state": target, "decision": decision,
                    "was_active": was_active,
                    "edit": None if v["status"] == "start" else (
                        {k: int(diff[k]) for k in ("files", "added", "removed")} if _edit_like(diff) else NOT_RECORDED),
                    "first_seen": ap["proposed_at"], "kind": kind_of(v)})
            else:  # one id, two runs: one entry; the more decided state wins, was_active if either says so
                report["ids seen again in a later run (merged)"] += 1
                merged = _merge_state(entry["state"], target)
                emit(repo, "state.changed", {
                    "id": vid, "state": merged, "decision": decision if merged != entry["state"] else entry["decision"],
                    "was_active": entry["was_active"] is True or was_active, "run_id": None, "number": None,
                    "appearance": None, "active_created": None})
            emit(repo, "appearance.added", {"id": vid, "appearance": ap})
            report["appearances"] += 1
            if lv is None:
                report["appearances without a loop-version id"] += 1
            if ap["proposed_at"] == NOT_RECORDED:
                report["appearances with no proposed time (feed cut or never fed)"] += 1
            if v["tree_hash"] is None:
                report["versions with no tree hash (export refused)"] += 1
            if v["status"] != "start" and s.entries[vid]["edit"] == NOT_RECORDED:
                report["candidates with no edit counts"] += 1
        found = _active_target(meta, state)
        if found is not None and found[0] in s.entries:  # runs go oldest first (by creation: the migration's order):
            # each run's set-active line is written, so the newest wins and the live sync never writes it again
            _set_active(s, lambda etype, data, r=repo: emit(r, etype, data), found[0], run["run_id"], found[1])
    for repo, s in stores.items():
        if s.active is not None:
            report["active entries"] += 1
        else:
            report["repos with no approved version in a kept run (active: not recorded)"] += 1
        report["entries"] += len(s.entries)
        report["same-rules groups (one tree, several ids)"] += len(s.same_rules())
        numbers: dict[int, set] = {}
        for e in s.entries.values():
            for a in e["appearances"]:
                numbers.setdefault(a["number"], set()).add(e["rules_id"])
        report["number collisions (one number, different rules)"] += sum(1 for r in numbers.values() if len(r) > 1)
        report["not-recorded fields"] += sum(
            1 for e in s.entries.values() for k in ENTRY if e.get(k) == NOT_RECORDED) + sum(
            1 for e in s.entries.values() for a in e["appearances"] for k in APPEARANCE if a.get(k) == NOT_RECORDED)
    return events, report


# --- the cap -------------------------------------------------------------------------------------------------------------
def archive_plan(store: Store, protected: Iterable[str], cap: int | None = None, low: int | None = None) -> list[str]:
    """The ids to archive once the store holds more than `cap` entries, down to `low` (default `cap`; the wiring
    passes LOW_WATER of it, so one archive holds many entries, not one per save): the oldest `rejected` first, then the
    oldest `retired` never active, then the other retired; never `active`, `approved`, `shadow` or `candidate`, never
    the store's active id, never a protected one (a version of a run the state keeps). Fewer when not enough may go."""
    cap = MAX_ENTRIES if cap is None else cap
    if len(store.entries) <= cap:
        return []
    over = len(store.entries) - (cap if low is None else min(low, cap))
    keep = set(protected) | ({store.active} if store.active else set())
    order = sorted(store.entries.values(), key=lambda e: e["created_seq"])
    out = []
    tiers = (lambda e: e["state"] == "rejected",
             lambda e: e["state"] == "retired" and e["was_active"] is not True,  # fix round 7: never-active first
             lambda e: e["state"] == "retired" and e["was_active"] is True)
    for tier in tiers:
        for e in order:
            if len(out) >= over:
                return out
            if tier(e) and e["id"] not in keep:
                out.append(e["id"])
    return out


def proposed_time(a: Mapping) -> float | None:
    """An appearance's proposed time as a number (None: not recorded)."""
    t = a.get("proposed_at")
    return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else None


def run_starts(known: Mapping, entries: Iterable[Mapping]) -> dict:
    """5.2 FX1 (D9 E-M2): `known` (an archive header's run starts, see _run_starts_ok; {} for none) with the runs of
    `entries` added: each run's earliest proposed time over both (None while none of its times is recorded); a run with
    no recorded id is left out. Past MAX_ARCHIVED_RUNS the oldest timed runs fold into the count. {} when no run."""
    runs = dict(known.get("runs", {}))
    folded, until = int(known.get("folded", 0)), known.get("until")
    for e in entries:
        for a in e.get("appearances") or []:
            rid = a.get("run_id")
            if not isinstance(rid, str) or rid == NOT_RECORDED:
                continue
            t = proposed_time(a)
            if rid not in runs:
                runs[rid] = t
            elif t is not None:
                runs[rid] = t if runs[rid] is None else min(runs[rid], t)
    over = len(runs) - MAX_ARCHIVED_RUNS
    if over > 0:
        timed = sorted((t, rid) for rid, t in runs.items() if t is not None)[:over]
        for t, rid in timed:
            del runs[rid]
            folded, until = folded + 1, t if until is None else max(until, t)
        while len(runs) > MAX_ARCHIVED_RUNS:  # (only untimed ones left over the cap: they would number nothing)
            runs.pop(next(rid for rid, t in runs.items() if t is None))
    if not runs and not folded:
        return {}
    return {"runs": runs, "folded": folded, "until": until}


def compact(store: Store, ids: Iterable[str], archive_file: str, now: float) -> tuple[bytes, bytes]:
    """(the archive file's bytes, the new live file's bytes): every line of the archived entries moves to the archive (a
    chain of its own, the same events); the live file starts with an `archived` line naming each archive and its count,
    then the other events re-chained in their order."""
    gone = set(ids)
    if not gone or not ARCHIVE_RX.fullmatch(archive_file):
        raise LineageError("Nothing to archive.")
    moved = [e for e in store.events if e[0] != "archived" and e[2].get("id") in gone]
    kept = [e for e in store.events if e[0] != "archived" and e[2].get("id") not in gone]
    numbers = [a["number"] for i in gone for a in store.entries[i]["appearances"]]
    header = {"archives": [*store.archives, {"file": archive_file, "count": len(gone)}],
              "archived_count": store.archived_count + len(gone),
              "max_number": max([store.archived_max_number, *numbers])}
    batches = dict(store.archived_batches)  # fix round 7: the highest batch used per pin survives the move
    trees = dict(store.archived_trees)  # 5.2 D3q: per shadow tree for a line that names one, per pin for an older one
    for etype, _at, data in store.events:
        if etype == "promotion" and data["action"] == "shadow_started":
            numbers, batch = data["shadow"], data["shadow"]["batch"]
            into, key = (trees, numbers["tree"]) if "tree" in numbers else (batches, numbers["pin_hash"])
            into[key] = max(into.get(key, 0), batch)
    if batches:
        header["shadow_batches"] = batches
    if trees:
        header["shadow_trees"] = trees
    starts = run_starts(store.archived_run_starts, (store.entries[i] for i in gone))  # 5.2 FX1 (D9 E-M2)
    if starts:
        header["run_starts"] = starts
    if store.pin_looks:  # 5.2 DF-A: the unseen-look count survives the move (the kept lines are already in it)
        header["pin_looks"] = dict(store.pin_looks)
        header["looks_lines"] = len(kept)
    archive, _s, _h = encode_events(moved)
    live, _s, _h = encode_events([("archived", now, header), *kept])
    return archive, live


def store_counts(store: Store) -> dict:
    """A repo's migration report (counts only): entries, appearances, pruned-run entries, not-recorded fields."""
    aps = [a for e in store.entries.values() for a in e["appearances"]]
    return {"entries": len(store.entries), "appearances": len(aps),
            "pruned_run_entries": sum(1 for e in store.entries.values() if e["source"] == "versions_list"),
            "appearances_without_loop_version_id": sum(1 for a in aps if a["loop_version_id"] is None),
            "not_recorded_fields": sum(1 for e in store.entries.values() for k in ENTRY if e.get(k) == NOT_RECORDED)
            + sum(1 for a in aps for k in APPEARANCE if a.get(k) == NOT_RECORDED),
            "active": 1 if store.active else 0, "same_rules_groups": len(store.same_rules())}


# --- the read routes' shapes (numbers, hashes and fixed labels only) --------------------------------------------------------
VIEW_APPEARANCES = 100  # per entry in a lineage answer (the newest; the rest counted)


def entry_view(e: Mapping, ordinals: Mapping | None = None) -> dict:
    """One entry as the lineage route serves it: its first number names it on the page. 5.2 SF2: each appearance's
    run_ordinal is its run's number in `ordinals` (loop_wiring.timed_run_ordinals: the A/B pickers' rule), None when
    the run has none (untimed, not recorded, or no ordinals given)."""
    numbers = sorted({a["number"] for a in e["appearances"]})
    aps = e["appearances"]
    ordinals = ordinals or {}
    shown = aps[-VIEW_APPEARANCES:]
    if numbers and len(aps) > VIEW_APPEARANCES:  # 5.2 FX1 (D9 E-L4): the first appearance with its own number always
        # shows (the page names the version's run from it), with the newest others
        first = next(i for i, a in enumerate(aps) if a["number"] == numbers[0])
        if first < len(aps) - VIEW_APPEARANCES:
            shown = [aps[first], *aps[-(VIEW_APPEARANCES - 1):]]
    return {"id": e["id"], "number": min(numbers) if numbers else None, "numbers": numbers[:200],
            "commit": e["commit"], "tree_hash": e["tree_hash"], "rules_id": e["rules_id"], "made_from": e["made_from"],
            "parent_id": e["parent_id"], "state": e["state"], "decision": e["decision"], "was_active": e["was_active"],
            "edit": e["edit"], "first_seen": e["first_seen"], "source": e["source"], "kind": e.get("kind"),
            "appearances": [{"sim": None, **a, "run_ordinal": ordinals.get(a["run_id"])
                             if isinstance(a.get("run_id"), str) else None}
                            for a in json.loads(json.dumps(shown))],
            "appearances_total": len(aps)}


# --- 5.2 D2: transfer across tasks (plan §5): recorded, and "unproven" until a second task gains ---------------------------
TRANSFER_STATES = ("unproven", "proven")


NOT_A_TASK_RX = re.compile(r"fixture|demo|template", re.IGNORECASE)  # (D2 review 2) never counted as a task


def task_key(name, *labels) -> str | None:
    """The task a loop repo stands for (D2 review 2): its loop's declared name (loop.json "name", spaces and case
    aside), so a copied or moved repo, or two repos of one task, count once. None (not counted) without a declared name,
    or when the name or any label (the repo's name in Settings, its folder name) marks a fixture, demo, template or toy
    loop (the demo server's loops never reach a real lineage at all)."""
    if not isinstance(name, str) or not name.strip():
        return None
    if any(isinstance(t, str) and NOT_A_TASK_RX.search(t) for t in (name, *labels)):
        return None
    return " ".join(name.split()).casefold()


def transfer_view(stores: Mapping[str, Store], tasks: Mapping[str, str | None]) -> list[dict]:
    """Per derived try kind, across tasks (`tasks`: repo id -> task_key; a repo without a task is not counted): in how
    many tasks a version of that kind gained on the task's own unseen items (its judgement says better, beyond the
    noise), and how many tasks tried it. A kind that gained in fewer than two tasks is "unproven"; in two or more,
    "proven". Numbers and fixed labels only. Read from the lineage (the user's and stage 6's view): never from or into a
    writer's frame."""
    gained: dict[str, set] = {}
    tried: dict[str, set] = {}
    for repo_id, store in stores.items():
        repo = tasks.get(repo_id)
        if repo is None:
            continue
        for e in store.entries.values():
            kind = (e.get("kind") or {}).get("derived")
            if kind not in loop_gates.TRY_KINDS:
                continue
            tried.setdefault(kind, set()).add(repo)
            if any(isinstance(a.get("judgement"), Mapping) and a["judgement"].get("label") == "better"
                   for a in e["appearances"]):
                gained.setdefault(kind, set()).add(repo)
    return [{"kind": kind, "tasks_tried": len(tried[kind]), "tasks_gained": len(gained.get(kind, ())),
             "status": "proven" if len(gained.get(kind, ())) >= 2 else "unproven"}
            for kind in loop_gates.TRY_KINDS if kind in tried]
