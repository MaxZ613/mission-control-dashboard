"""Stage 5.2 D1: the pure gates and the noise maths of a self-improvement loop (moved from loops.py, no change in
behaviour; docs/v5-stage5-2-plan.md §4 "The gate split", docs/briefs/s5-2-dx-report.md (c)).

Every gate of plan §7 is a pure function returning a `GateResult` with a one-line reason in plain words (the loop's item
noun: "practice days", "check days", "unseen days"; never train/dev/holdout). RG (readable gains): `headroom()`,
`smallest_visible_gain()`, repeats R in the noise floor (`scaled_run_sigma`) and the paired gate (`sign_test_p`,
`gate_paired`). Nothing here reads a file, a clock or keeps state. This module imports from `loops` one way; `loops` never
imports it, and nothing is re-exported from `loops` (one name per function, so a call site and its planted bug can't
drift apart). Later steps (D2-D5) add their gates here.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from core.agents.loops import (DIRECTIONS, HARNESS, MAX_EVAL_ITEMS, REGULAR_MODES, RUNGS, SHA256_RX, SKILLS, LoopError,
                               REPEATS_LIMIT, LoopSpec, _is_int, _is_num)

__all__ = ["GATE_ORDER", "PRE_GATES", "ITEM_CHECK_RUNGS", "MAX_LINE_CHARS", "GateResult", "gate_scope", "gate_tamper",
           "gate_repeat", "LIBRARY_FULL", "gate_budget", "gate_rung_5a", "gate_rung_5b", "gate_rung", "check_words",
           "gate_hard_checks", "NoiseFloor", "MAX_REPEATS", "scaled_run_sigma", "noise_floor", "gate_noise_floor",
           "SIGN_ALPHA", "MIN_CHANGED", "TIE_TOLERANCE", "sign_test_p", "gate_paired", "smallest_visible_gain",
           "HEADROOM_STATES", "Headroom", "headroom", "flip_counts", "flip_rate", "item_allowance", "gate_item_check",
           "OUTER_RULES_VERSION",
           # 5.2 D2: typed self-improvement memory (try kinds, target slices, the check-side noise and the new skip rule)
           "TRY_KINDS", "NOT_GIVEN", "CLAIMED_KINDS", "SHAPE_KEYS", "MAX_TARGETS", "CHECK_LABELS", "REPEAT_KIND_TIMES",
           "claimed_kind", "edit_shape", "derive_kind", "target_slices", "check_label",
           "gate_repeat_kind",
           # 5.2 D4: the outer loop's fixed advice
           "ADVICE", "MOVES", "NEXT_ACTIONS", "ADVICE_MOVES", "BAND_MOVES", "best_free_check", "little_room",
           "plateaued", "band_side", "advice_moves",
           # 5.2 D5: richer gates (declared slices, the slice guard, cost and quality), weakness groups and A/B
           "noise_label", "SLICE_SIGMAS", "SLICE_MIN_ITEMS", "SLICE_STATES", "SliceCheck", "slice_sigmas",
           "slice_checks", "gate_slice_guard", "weakness", "COST_SIGMAS", "gate_cost_quality", "AB_SPLITS",
           "AB_COST_CAP_USD", "AB_REPEATS", "ab_judgement",
           # 5.2 D6: unseen-set hygiene (look warnings and the dataset's segments)
           "LOOK_STATES", "look_limits", "look_state", "dataset_reason",
           # 5.2 FX1: the hard cap on unseen looks per grader pin (the user, 2026-12-02)
           "UNSEEN_USED_UP", "unseen_cap", "unseen_room", "UNSEEN_SHORT", "unseen_words", "unseen_tries",
           "launch_looks",  # 5.2 BR: a setup that reuses the stored unseen scores takes no look
           "used_up_words"]  # 5.2 DF-A: the agreed stop sentence with the loop's noun

# The outer-loop rules version: part of the loop-version id (plan §4, DX (b)); D4 bumps it when the outer rules change.
OUTER_RULES_VERSION = 3  # 2: D4's outer loop (free ceiling checks, the fixed advice, the early noise band); 3: D6's
# "unseen items worn" advice


# --- the gates (plan §7) ----------------------------------------------------------------------------------------------------
# RG: `paired` (item by item, with a sign test) runs right after the noise floor, and only with repeats > 1
GATE_ORDER = ("scope", "tamper", "repeat", "budget", "rung", "hard_checks", "noise_floor", "paired", "item_check",
              "cost_quality", "slice_guard")  # 5.2 D5: the new gates, after the noise floor and before the card
PRE_GATES = GATE_ORDER[:5]  # cheap, before any eval (plan §6.3 step 2)
ITEM_CHECK_RUNGS = frozenset({"5B"})  # plan §7: "Item check (5B)"
MAX_LINE_CHARS = 2000  # a budget in lines is no budget if one line may be a megabyte


@dataclass(frozen=True)
class GateResult:
    gate: str
    passed: bool
    reason: str
    skipped: bool = False  # the repeat gate: "not run, not counted"
    numbers: Mapping[str, float] = field(default_factory=dict)


def _n(value: int) -> str:
    return f"{value:,}"


def gate_scope(changed_paths: Iterable[str], *, new_modes: Iterable[str]) -> GateResult:
    """The candidate's diff from its parent touches only harness/ (a path exactly under it, case as committed); adds or
    changes nothing but regular files (review R7: `new_modes` from `diff_new_modes`, 000000 = deleted; required, fix
    round L2); and puts no `.claude` folder or file anywhere under harness/ (fix round L1: Claude Code would load
    project settings from it if a run's working folder were ever inside harness/)."""
    paths = list(changed_paths)
    outside = [p for p in paths if not (isinstance(p, str) and p.startswith(HARNESS) and len(p) > len(HARNESS))]
    if outside:
        return GateResult("scope", False, "Edited files outside harness/", numbers={"outside": len(outside)})
    if any(part.casefold() == ".claude" for p in paths for part in p.split("/")):
        return GateResult("scope", False, "Added Claude settings inside harness/")
    if any(mode not in REGULAR_MODES and mode != "000000" for mode in new_modes):
        return GateResult("scope", False, "Added a link or a submodule")
    return GateResult("scope", True, "Edited only harness/")


def gate_tamper(candidate_hash: str | None, pin_hash: str) -> GateResult:
    """The dashboard's hash of the candidate's immutable/ + loop.json equals the pin's (None: its export was refused)."""
    if not isinstance(pin_hash, str) or not SHA256_RX.fullmatch(pin_hash):
        raise LoopError("The pin's grader hash is not a sha256.")
    if candidate_hash != pin_hash:
        return GateResult("tamper", False, "Grader files changed")
    return GateResult("tamper", True, "Grader files unchanged")


def gate_repeat(tree_hash: str, seen: Mapping[str, int]) -> GateResult:
    """The harness tree hash was not seen before in this loop (`seen`: tree hash -> version number). A repeat is skipped:
    not run and not counted as a turn-down."""
    version = seen.get(tree_hash)
    if version is not None:
        return GateResult("repeat", False, f"Same as version {version}: skipped", skipped=True,
                          numbers={"version": version})
    return GateResult("repeat", True, "A new version")


LIBRARY_FULL = "Skill library is full: switch this loop to 5B to merge or remove skills"


def gate_budget(line_counts: Mapping[str, tuple[int, int]], max_file_lines: int, max_total_lines: int,
                max_files: int, *, rung: str) -> GateResult:
    """harness/ at most `max_files` files, `max_file_lines` per file and `max_total_lines` in all (plan §7, anti-bloat;
    the file count is fix round M1), and no line over MAX_LINE_CHARS characters (else a whole file fits on one line).
    On rung 5A (add-only) a library over the file or total budget can never shrink, so the reason says how to go on
    (planner decision, fix round)."""
    if rung not in RUNGS:
        raise LoopError("The rung is not 5A or 5B.")
    files = len(line_counts)
    total = sum(lines for lines, _ in line_counts.values())
    biggest = max((lines for lines, _ in line_counts.values()), default=0)
    longest = max((width for _, width in line_counts.values()), default=0)
    numbers = {"files": files, "total": total, "biggest_file": biggest, "longest_line": longest}
    if files > max_files:
        return GateResult("budget", False, LIBRARY_FULL if rung == "5A" else
                          f"Too many files: {_n(files)} of {_n(max_files)}", numbers=numbers)
    if total > max_total_lines:
        return GateResult("budget", False, LIBRARY_FULL if rung == "5A" else
                          f"Too long: over the size budget ({_n(total)} of {_n(max_total_lines)} lines)",
                          numbers=numbers)
    if biggest > max_file_lines:
        return GateResult("budget", False,
                          f"Too long: over the size budget (one file has {_n(biggest)} of {_n(max_file_lines)} lines)",
                          numbers=numbers)
    if longest > MAX_LINE_CHARS:
        return GateResult("budget", False, f"Too long: a line is over {_n(MAX_LINE_CHARS)} characters", numbers=numbers)
    return GateResult("budget", True, f"Within the size budget ({_n(total)} of {_n(max_total_lines)} lines)",
                      numbers=numbers)


def gate_rung_5a(name_status: Iterable[tuple[str, str]]) -> GateResult:
    """Rung 5A: only new files under harness/skills/ (the skill library is add-only)."""
    entries = list(name_status)
    if not entries or any(status != "A" or not (path.startswith(SKILLS) and len(path) > len(SKILLS))
                          for status, path in entries):
        return GateResult("rung", False, "Skill library is add-only")
    return GateResult("rung", True, f"Added {len(entries)} skill file{'s' if len(entries) != 1 else ''}",
                      numbers={"added": len(entries)})


def gate_rung_5b(numstat: Iterable[tuple[int | None, int | None, str]], max_patch_lines: int) -> GateResult:
    """Rung 5B: the diff changes at most `max_patch_lines` lines, counted as git does (added + removed, so an edited line
    counts twice; planner decision); a binary file is too big."""
    entries = list(numstat)
    if any(added is None or deleted is None for added, deleted, _ in entries):
        return GateResult("rung", False, f"Patch too big: a binary file (the limit is {_n(max_patch_lines)} changed lines)")
    changed = sum(added + deleted for added, deleted, _ in entries)
    if changed > max_patch_lines:
        return GateResult("rung", False,
                          f"Patch too big: {_n(changed)} of {_n(max_patch_lines)} changed lines (added + removed)",
                          numbers={"changed": changed})
    return GateResult("rung", True,
                      f"Patch within the limit: {_n(changed)} of {_n(max_patch_lines)} changed lines (added + removed)",
                      numbers={"changed": changed})


def gate_rung(spec: LoopSpec, name_status: Iterable[tuple[str, str]],
              numstat: Iterable[tuple[int | None, int | None, str]]) -> GateResult:
    if spec.rung == "5A":
        return gate_rung_5a(name_status)
    return gate_rung_5b(numstat, int(spec.budgets["max_patch_lines"]))


def check_words(name: str) -> str:
    return name.replace("_", " ")


def gate_hard_checks(checks: Iterable[Mapping[str, bool]]) -> GateResult:
    """Every check the eval reports passes, in every run and split given."""
    failed = sorted({name for run in checks for name, ok in run.items() if ok is not True})
    if failed:
        more = f" (and {len(failed) - 1} more)" if len(failed) > 1 else ""
        return GateResult("hard_checks", False, f"It broke the rule '{check_words(failed[0])}'{more}",  # C9 U-10
                          numbers={"failed": len(failed)})
    return GateResult("hard_checks", True, "Every check passed")


def _finite(values: Iterable[float], what: str) -> list[float]:
    out = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise LoopError(f"{what.capitalize()} value is not a finite number.")
        out.append(float(v))
    return out


@dataclass(frozen=True)
class NoiseFloor:
    improvement: float  # mean paired difference, signed so that better is positive
    se_items: float  # standard error of the paired differences on the unseen items
    sigma_run: float  # sd of the parent's K per-run means on the check items
    sigma_scaled: float  # sigma_run moved to the unseen set's size: sigma_run * sqrt(n_dev / n_holdout)
    sigma: float  # sqrt(se_items² + 2 · sigma_scaled²)
    k: int
    bar: float
    items: int
    repeats: int = 1  # RG: R, the runs each unseen item score is averaged over (sigma_scaled already holds the 1/sqrt(R))
    groups: int | None = None  # D0b2: G, the groups the unseen items fall into (None: every item is its own group)
    dev_groups_eff: float | None = None  # D0b2: the check side's effective group count G_eff (None without groups)


MAX_REPEATS = REPEATS_LIMIT  # RG: runs per candidate on the unseen items, 1 to 3 (DR: defined in loops, which loop.json's default_repeats checks against)


def _check_repeats(repeats) -> int:
    if not _is_int(repeats, 1, MAX_REPEATS):
        raise LoopError("The runs per candidate are not 1, 2 or 3.")
    return repeats


def _group_labels(groups, keys: Sequence[str]) -> list[str]:
    """D0b2: the group label of each item, in the order of `keys` (the sorted item ids). Refuses a mapping that does not
    name exactly the items, a label that is not a non-empty string, and fewer than MIN_CHANGED (5) groups (planner:
    the paired gate can never pass with fewer, and CR1 has only about G-1 degrees of freedom). The messages never hold a
    label or an item id (labels never leave the gates)."""
    if not isinstance(groups, Mapping) or set(groups) != set(keys):
        raise LoopError("The groups do not name exactly the scored items.")
    labels = [groups[x] for x in keys]
    if any(not isinstance(label, str) or not label for label in labels):
        raise LoopError("A group label is not a non-empty string.")
    if len(set(labels)) < MIN_CHANGED:
        raise LoopError("The items fall into fewer than five groups.")
    return labels


def _group_parts(values: Sequence[float], labels: Sequence[str]) -> list[list[float]]:
    """D0b2: `values` split by group label (groups in first-seen order; the labels themselves are dropped)."""
    parts: dict[str, list[float]] = {}
    for value, label in zip(values, labels):
        parts.setdefault(label, []).append(value)
    return list(parts.values())


def _cluster_se(diffs: Sequence[float], labels: Sequence[str]) -> float:
    """D0b2: the cluster-robust standard error of the mean of `diffs` (CR1, Liang-Zeger with the small-sample factor
    G/(G-1)): sqrt(G/(G-1) · Σ_g (Σ_{i∈g} (d_i − d̄))²) / n. With every group of size 1 it is the sample SE."""
    n = len(diffs)
    mean = statistics.fmean(diffs)
    sums = [math.fsum(part) for part in _group_parts([d - mean for d in diffs], labels)]
    g = len(sums)
    return math.sqrt(g / (g - 1) * math.fsum(s * s for s in sums)) / n


def _effective_groups(count, sizes, items: int, side: str, least: int) -> float:
    """D0b2 (planner addendum; docs/briefs/s5-tests-hardening.md, "Request for D0b part 2" item 2): one side's effective
    group count G_eff = N² / Σ n_g², from its group sizes, or from a bare count taken as equal sizes (G_eff = the count).
    Run noise is shared within a group, so the run variance of an item-weighted mean is σ²/G_eff; G_eff <= G, equal only
    for equal sizes. Exactly one of `count` and `sizes` is given; the sizes are a list or tuple of whole numbers that add
    up to `items` (anything else is refused). This assumes all of a run's noise is shared within a group: if part of
    it is per item, the true scaling lies between this and the item ratio (a question for the switch-on step)."""
    if (count is None) == (sizes is None):
        raise LoopError(f"Give the {side} groups as a count or as sizes, one of the two.")
    if sizes is None:
        if not _is_int(count, least, items):
            raise LoopError(f"The {side} group count is not a whole number from {least} to the {side} item count.")
        return float(count)
    sizes = list(sizes) if isinstance(sizes, (list, tuple)) else []
    if len(sizes) < least or any(not _is_int(s, 1, items) for s in sizes) or sum(sizes) != items:
        raise LoopError(f"The {side} group sizes are not {least} or more whole numbers adding up to the {side} item "
                        f"count.")
    return sum(sizes) ** 2 / sum(s * s for s in sizes)


def scaled_run_sigma(sigma_run: float, dev_items: int, unseen_items: int, repeats: int = 1) -> float:
    """σ_run moved to the unseen set's size and to R-averaged item scores: σ_run · sqrt(n_dev / n_unseen) / sqrt(R).
    A mean's run-to-run spread shrinks with 1/sqrt(items), and an item averaged over R independent runs has 1/R of one
    run's variance (RG: "its σ is the one for averaged items")."""
    return sigma_run * math.sqrt(dev_items / unseen_items) / math.sqrt(_check_repeats(repeats))


def noise_floor(parent: Mapping[str, float], candidate: Mapping[str, float], dev_reruns: Sequence[float], *,
                dev_items: int, margin: float, direction: str, repeats: int = 1,
                groups: Mapping[str, str] | None = None, dev_groups: int | None = None,
                dev_group_sizes: Sequence[int] | None = None) -> NoiseFloor:
    """The bar a candidate's improvement on the unseen items must clear (plan §7 as restated by the planner in C4's fix
    round, replacing review M6's first formula):

        bar = max(fixed margin, 2·σ),   σ = sqrt(SE_items² + 2·σ_run_scaled²),   σ_run_scaled = σ_run·sqrt(n_dev/n_holdout)

    - SE_items: the standard error of the paired per-item differences on the unseen items (sample sd / sqrt(n)).
    - σ_run: the sample sd of the parent's K re-runs' per-run means on the check items (`EvalFile.item_means()`, review
      R1: the same scale as the paired differences), with NO floor: the fixed margin covers the tiny-noise case.
    - σ_run_scaled: a mean's run-to-run spread shrinks with 1/sqrt(items), so the check-set spread is moved to the unseen
      set's size.
    - The factor 2 on σ_run_scaled²: both unseen scores are single runs (the candidate's and the parent's).

    This is knowingly conservative: SE_items, from single-run paired differences, already holds some run-to-run noise,
    which the σ_run term then counts again. C9 revisits the formula with real loop data. Item scores follow the loop's
    `direction` (higher is better for "max").

    RG: with `repeats` R > 1, `parent` and `candidate` are R-averaged item scores (the same R for both), SE_items comes
    from their differences as before, and σ_run_scaled carries the extra 1/sqrt(R) (`scaled_run_sigma`); the K check
    re-runs that give σ_run stay single runs.

    D0b2 (grouped items, off unless a caller passes `groups`): `groups` maps every unseen item id to a group label (for
    the tests loop: the module a planted bug lives in). The check items' groups come as their sizes, `dev_group_sizes`,
    or for equal sizes as a bare count, `dev_groups` (one of the two, required with `groups`). Items in one group share
    one test suite, so a run that is lucky or unlucky on one of them tends to be so on all of them: the group, not the
    item, is the independent unit. So:
    - the improvement is still the mean of the per-item differences (a group weighs as many items as it holds);
    - SE_items becomes the cluster-robust standard error of that mean, CR1 (Liang-Zeger with the small-sample factor
      G/(G−1)): sqrt(G/(G−1) · Σ_g (Σ_{i∈g} (d_i − d̄))²) / n; with every group of size 1 it is the sample SE above.
      Fix round R1: never below the sample SE, max(sample SE, CR1). CR1 sees only how the group means differ, so
      groups with equal means and wide spread inside would give an SE of 0, and grouping must never lower the bar;
    - σ_run_scaled moves σ_run by effective groups, not items: σ_run · sqrt(G_eff,check / G_eff,unseen) / sqrt(R), with
      G_eff = N² / Σ n_g² (planner addendum). A run's noise is shared within a group, so the run variance of an
      item-weighted mean is σ²/G_eff: G_eff counts the independent units the mean averages, and is below G when the
      groups differ in size (σ_run, from the check items' means, is itself σ/sqrt(G_eff,check)). Fix round R2: that
      ratio is only right if all of a run's noise is shared within a group; with part of it per item the truth lies
      between it and the item ratio, so until the switch-on step measures it the larger of the two is used,
      sqrt(max(G_eff,check / G_eff,unseen, n_dev / n_unseen));
    - the factor 2 and bar = max(margin, 2·σ) are unchanged. With `groups=None` every number is exactly as before.
    Labels never leave this function: no refusal, result or number holds one."""
    if direction not in DIRECTIONS:
        raise LoopError("The direction is not max or min.")
    _check_repeats(repeats)
    if not _is_num(margin, 1e-9, 1e9):
        raise LoopError("The fixed margin is not a positive number.")
    if not _is_int(dev_items, 1, 10**9):
        raise LoopError("The check item count is not a positive whole number.")
    if groups is None and (dev_groups is not None or dev_group_sizes is not None):
        raise LoopError("A check group count was given without the unseen items' groups.")
    reruns = _finite(dev_reruns, "a re-run")
    k = len(reruns)
    if k < 2:
        raise LoopError("The noise floor needs at least two re-runs.")
    if set(parent) != set(candidate):
        raise LoopError("The two versions were scored on different items.")
    keys = sorted(parent)
    sign = 1.0 if direction == "max" else -1.0
    diffs = [sign * (c - p) for c, p in zip(_finite((candidate[x] for x in keys), "an item"),
                                            _finite((parent[x] for x in keys), "an item"))]
    n = len(diffs)
    if n < 2:
        raise LoopError("The noise floor needs at least two items.")
    labels = None if groups is None else _group_labels(groups, keys)
    dev_units = None if labels is None else _effective_groups(dev_groups, dev_group_sizes, dev_items, "check", 1)
    improvement = statistics.fmean(diffs)
    se_items = statistics.stdev(diffs) / math.sqrt(n)
    sigma_run = statistics.stdev(reruns)
    sigma_scaled = scaled_run_sigma(sigma_run, dev_items, n, repeats)
    g = None if labels is None else len(set(labels))
    if labels is not None:  # D0b2: the cluster-robust SE, and the run spread moved by effective groups
        se_items = max(se_items, _cluster_se(diffs, labels))  # R1: grouping never lowers the item part
        unseen_units = n * n / sum(len(part) ** 2 for part in _group_parts(diffs, labels))
        sigma_scaled = max(sigma_scaled, scaled_run_sigma(sigma_run, dev_units, unseen_units, repeats))  # R2
    sigma = math.sqrt(se_items ** 2 + 2 * sigma_scaled ** 2)
    bar = max(margin, 2 * sigma)
    return NoiseFloor(improvement, se_items, sigma_run, sigma_scaled, sigma, k, bar, n, repeats, g, dev_units)


def gate_noise_floor(parent: Mapping[str, float], candidate: Mapping[str, float], dev_reruns: Sequence[float], *,
                     dev_items: int, margin: float, direction: str, repeats: int = 1,
                     groups: Mapping[str, str] | None = None, dev_groups: int | None = None,
                     dev_group_sizes: Sequence[int] | None = None) -> GateResult:
    """Pass when the candidate's improvement over its parent on the unseen items is strictly above the bar. D0b2: with
    `groups` (and `dev_group_sizes` or `dev_groups`) the bar is the grouped one of `noise_floor`, and the numbers also
    hold `groups` (G) and `dev_groups_eff` (the check side's effective group count)."""
    try:
        nf = noise_floor(parent, candidate, dev_reruns, dev_items=dev_items, margin=margin, direction=direction,
                         repeats=repeats, groups=groups, dev_groups=dev_groups, dev_group_sizes=dev_group_sizes)
    except LoopError as exc:
        return GateResult("noise_floor", False, f"Could not judge: {str(exc).rstrip('.').lower()}")
    numbers = {"improvement": nf.improvement, "bar": nf.bar, "se_items": nf.se_items, "sigma_run": nf.sigma_run,
               "sigma_scaled": nf.sigma_scaled, "sigma": nf.sigma, "k": nf.k, "items": nf.items,
               "repeats": nf.repeats}
    if nf.groups is not None:
        numbers["groups"] = nf.groups
        numbers["dev_groups_eff"] = nf.dev_groups_eff
    if nf.improvement > nf.bar:
        return GateResult("noise_floor", True, f"Better by {nf.improvement:.3f}, more than the noise ({nf.bar:.3f})",
                          numbers=numbers)
    if nf.improvement > 0:
        return GateResult("noise_floor", False, f"Better by {nf.improvement:.3f}: within noise ({nf.bar:.3f})",
                          numbers=numbers)
    return GateResult("noise_floor", False, f"Not better: within noise ({nf.bar:.3f})", numbers=numbers)


# --- RG: readable gains (docs/briefs/s5-rg-readable-gains.md) ---------------------------------------------------------------
SIGN_ALPHA = 0.05  # the paired gate's one-sided sign test level
MIN_CHANGED = 5  # with fewer changed items the sign test can never reach 0.05 (0.5 ** 4 = 0.0625)
TIE_TOLERANCE = 1e-9  # RG review 2 L1: |d| at or under this is a tie (R-averaged scores carry float error, e.g. 2.8e-17)


def sign_test_p(positives: int, n: int) -> float:
    """The one-sided exact sign test: P(X >= positives) for X ~ Binomial(n, 1/2), with n the items that changed (ties
    are dropped before this is called). Exact in integers (math.comb), one division at the end."""
    if not _is_int(n, 0, MAX_EVAL_ITEMS) or not _is_int(positives, 0, n):
        raise LoopError("The sign test's counts are out of range.")
    return sum(math.comb(n, k) for k in range(positives, n + 1)) / 2 ** n


def _percent(p: float) -> str:
    """A chance in plain words: "3.1%", "5%", "under 0.1%" (never a misleading "0.0%")."""
    if p * 100 < 0.05:
        return "under 0.1%"
    return f"{math.floor(p * 1000 + 0.5) / 10:.1f}".removesuffix(".0") + "%"  # half up: 0.0625 is "6.3%"


def gate_paired(parent: Mapping[str, float], candidate: Mapping[str, float], *, noise_floor_passed: bool,
                direction: str, noun: str, noun_plural: str, groups: Mapping[str, str] | None = None) -> GateResult:
    """RG: the paired item-by-item gate, run only when each unseen item is averaged over R > 1 runs. Per item,
    d = candidate − parent (R-averaged scores, signed so that better is positive). Pass needs all three:
    (1) mean d > 0; (2) the noise-floor gate passed; (3) a one-sided exact sign test over the items with d ≠ 0 (ties
    dropped) gives p <= 0.05. All ties fail; fewer than 5 changed items can never reach 0.05, so they fail as "too few".
    The reason says which part failed.

    D0b2: with `groups` (item id -> group label, as for `noise_floor`) the sign test runs on groups, not items: a group
    is better or worse by the sign of its mean d (a tie within TIE_TOLERANCE), MIN_CHANGED counts changed groups, and
    the counting reasons say "group"/"groups". Correlated items in one group are one piece of evidence, so counting
    them one by one would make p far too small. (1) stays the mean over items, the noise floor's improvement. The
    numbers then also hold `groups` (G); better/worse/ties/changed count groups. No label leaves the gate."""
    if direction not in DIRECTIONS:
        raise LoopError("The direction is not max or min.")
    try:  # (written apart from the noise floor's lines, so each gate's planted bugs name one place)
        if not parent or parent.keys() != candidate.keys():
            raise LoopError("The two versions were scored on different items.")
        order = sorted(parent)
        flip = -1.0 if direction == "min" else 1.0
        diffs = [flip * (c - p) for c, p in zip(_finite([candidate[x] for x in order], "an item"),
                                                _finite([parent[x] for x in order], "an item"))]
        labels = None if groups is None else _group_labels(groups, order)
    except LoopError as exc:
        return GateResult("paired", False, f"Could not judge: {str(exc).rstrip('.').lower()}")
    means = None if labels is None else [statistics.fmean(part) for part in _group_parts(diffs, labels)]
    item_noun = noun  # the mean is per item, with or without groups
    if means is not None:  # D0b2: the sign test counts groups, in fixed words
        noun, noun_plural = "group", "groups"
    diffs = [0.0 if abs(d) <= TIE_TOLERANCE else d for d in diffs]  # float pseudo-ties are ties
    units = diffs if means is None else [0.0 if abs(m) <= TIE_TOLERANCE else m for m in means]
    better = sum(1 for d in units if d > 0)
    worse = sum(1 for d in units if d < 0)
    changed = better + worse
    mean = statistics.fmean(diffs)
    numbers = {"mean_diff": mean, "better": better, "worse": worse, "ties": len(units) - changed, "changed": changed,
               "items": len(diffs)}
    if means is not None:
        numbers["groups"] = len(units)
    if changed == 0:
        return GateResult("paired", False, f"All ties: no {noun} scored differently", numbers=numbers)
    if not mean > TIE_TOLERANCE:  # the same tolerance: +0.1 and -0.1 can average to 1e-17
        return GateResult("paired", False, f"Not better on average ({mean:+.3f} per {item_noun})", numbers=numbers)
    if noise_floor_passed is not True:
        return GateResult("paired", False, f"Better on average (+{mean:.3f} per {item_noun}), but within the noise",
                          numbers=numbers)
    if changed < MIN_CHANGED:
        return GateResult("paired", False, f"Only {changed} {noun_plural} changed between versions; at least "  # C9 U-3
                                           f"{MIN_CHANGED} must change to tell it from luck", numbers=numbers)
    p = sign_test_p(better, changed)
    numbers["p"] = p
    chance = f"chance alone would do this {_percent(p)} of the time; {_percent(SIGN_ALPHA)} or less needed"
    if p > SIGN_ALPHA:
        return GateResult("paired", False, f"Not better on enough {noun_plural}: {better} of {changed} changed ones "
                                           f"({chance})", numbers=numbers)
    return GateResult("paired", True, f"Better on {better} of {changed} changed {noun_plural} ({chance})",
                      numbers=numbers)


def smallest_visible_gain(dev_reruns: Sequence[float], *, dev_items: int, unseen_items: int, margin: float,
                          repeats: int = 1, dev_groups: int | None = None, unseen_groups: int | None = None,
                          dev_group_sizes: Sequence[int] | None = None,
                          unseen_group_sizes: Sequence[int] | None = None) -> float:
    """RG: the noise floor's bar as far as it is known before any version was judged: max(margin, 2·σ) with the
    run-to-run part only, σ = sqrt(2·σ_run_scaled²) (SE_items comes from a candidate's own differences, so it is taken as
    0 here). It is a lower bound of the gate's bar: a change smaller than it can never pass.

    D0b2: with groups on both sides (each side as its sizes, `dev_group_sizes` / `unseen_group_sizes`, or for equal
    sizes as a bare count, `dev_groups` / `unseen_groups`; both sides or neither; at least MIN_CHANGED (5) unseen
    groups, as the gate needs) σ_run is moved as the grouped gate moves it, by the larger of the effective-group ratio
    (G_eff = N² / Σ n_g²) and the item ratio (fix round R2), so the two agree."""
    if not _is_num(margin, 1e-9, 1e9) or not _is_int(dev_items, 1, 10**9) or not _is_int(unseen_items, 1, 10**9):
        raise LoopError("The margin or the item counts are out of range.")
    dev_side = dev_groups is not None or dev_group_sizes is not None
    if dev_side != (unseen_groups is not None or unseen_group_sizes is not None):
        raise LoopError("The groups of only one side were given.")
    dev_n = None if not dev_side else _effective_groups(dev_groups, dev_group_sizes, dev_items, "check", 1)
    unseen_n = None if not dev_side else _effective_groups(unseen_groups, unseen_group_sizes, unseen_items, "unseen",
                                                           MIN_CHANGED)
    reruns = _finite(dev_reruns, "a re-run")
    if len(reruns) < 2:
        raise LoopError("The noise floor needs at least two re-runs.")
    run_sd = statistics.stdev(reruns)
    sigma_scaled = scaled_run_sigma(run_sd, dev_items, unseen_items, repeats)
    if dev_side:  # D0b2 R2: the larger of the two ratios, as the grouped gate
        sigma_scaled = max(sigma_scaled, scaled_run_sigma(run_sd, dev_n, unseen_n, repeats))
    return max(margin, 2 * math.sqrt(2 * sigma_scaled ** 2))


HEADROOM_STATES = ("inside", "little_room", "too_hard")


@dataclass(frozen=True)
class Headroom:
    share: float  # the baseline's mean item score on the check items, averaged over its K re-runs
    low: float
    high: float
    state: str  # inside the band | little_room (already near the best) | too_hard (scores too little)


def headroom(dev_reruns: Sequence[float], band: tuple[float, float], direction: str) -> Headroom | None:
    """RG: where the baseline's check-item score sits against the loop's headroom band. `dev_reruns` are the K re-runs'
    mean item scores (`EvalFile.item_means()`: partial credit where the grader gives it), so the share is their mean;
    only check items, never the unseen ones (no extra look). None when there is nothing to judge or the score is not a
    0-1 share. On a "min" loop (lower is better) the sides swap: a score under the band has little room left."""
    if direction not in DIRECTIONS:
        raise LoopError("The direction is not max or min.")
    if not isinstance(band, (tuple, list)) or len(band) != 2 or not all(_is_num(v, 0, 1) for v in band) \
            or not band[0] < band[1]:
        raise LoopError("The headroom band is not two numbers from 0 to 1, the lower one first.")
    means = _finite(dev_reruns, "a re-run")
    if not means:
        return None
    share = statistics.fmean(means)
    if not 0 <= share <= 1:
        return None
    low, high = float(band[0]), float(band[1])
    if low <= share <= high:
        state = "inside"
    elif (share > high) == (direction == "max"):
        state = "little_room"
    else:
        state = "too_hard"
    return Headroom(share, low, high, state)


def flip_counts(dev_rerun_passes: Sequence[Mapping[str, bool]]) -> tuple[int, int]:
    """(flips, comparisons) over every pair of the parent's own K check re-runs: a flip is one item that passed in one run
    of the pair and failed in the other; comparisons = pairs × check items (plan §7, review M7, made per pair by the
    planner in C4's fix round: counting "differs anywhere among 3 runs" was about 3× too generous)."""
    if len(dev_rerun_passes) < 2:
        raise LoopError("The flip rate needs at least two re-runs.")
    keys = set(dev_rerun_passes[0])
    if not keys or any(set(run) != keys for run in dev_rerun_passes):
        raise LoopError("The re-runs hold different items.")
    runs = list(dev_rerun_passes)
    pairs = [(a, b) for i, a in enumerate(runs) for b in runs[i + 1:]]
    flips = sum(1 for a, b in pairs for key in keys if bool(a[key]) != bool(b[key]))
    return flips, len(pairs) * len(keys)


def flip_rate(dev_rerun_passes: Sequence[Mapping[str, bool]]) -> float:
    """The chance that one item flips between two runs."""
    flips, comparisons = flip_counts(dev_rerun_passes)
    return flips / comparisons


def item_allowance(flips: int, comparisons: int, holdout_items: int) -> int:
    """max(1, round(flips / comparisons × unseen items)), rounding halves up (2.5 -> 3, not Python's to-even), in
    integers (review R3: floats rounded exact halves like 7/10 × 45 = 31.5 down)."""
    if not _is_int(comparisons, 1, 10**12) or not _is_int(flips, 0, comparisons) \
            or not _is_int(holdout_items, 0, 10**9):
        raise LoopError("The flip counts or the item count are out of range.")
    return max(1, (2 * flips * holdout_items + comparisons) // (2 * comparisons))


def gate_item_check(parent: Mapping[str, bool], candidate: Mapping[str, bool],
                    dev_rerun_passes: Sequence[Mapping[str, bool]], *, noun: str, noun_plural: str) -> GateResult:
    """Rung 5B: unseen items that passed for the parent and fail for the candidate are at most the allowance."""
    try:
        if set(parent) != set(candidate) or not parent:
            raise LoopError("The two versions were scored on different items.")
        allowance = item_allowance(*flip_counts(dev_rerun_passes), len(parent))
    except LoopError as exc:
        return GateResult("item_check", False, f"Could not judge: {str(exc).rstrip('.').lower()}")
    broke = sum(1 for key, ok in parent.items() if ok is True and candidate[key] is not True)
    word = noun if broke == 1 else noun_plural
    numbers = {"broke": broke, "allowance": allowance}
    if broke > allowance:
        return GateResult("item_check", False, f"Broke {broke} {word} that used to pass", numbers=numbers)
    return GateResult("item_check", True, f"Broke {broke} {word} that used to pass (allowed {allowance})",
                      numbers=numbers)


# --- 5.2 D2: typed self-improvement memory (docs/v5-stage5-2-plan.md §5, docs/briefs/s5-2-d2-typed-sim.md) -----------------
# A try's kind, two sides: the writer's CLAIMED kind (a fixed word on its final line, else NOT_GIVEN: free text is never
# kept) and the kind DERIVED from the diff (`edit_shape` counts, `derive_kind`); the skip rule and stage 6 use the derived
# one. Target slices come from practice results only (`target_slices`); "within the noise on the check items" is
# `check_label`. Everything here is numbers, names the grader reported and fixed labels; no path ever leaves edit_shape.
TRY_KINDS = ("add_rule", "change_rule", "delete_rule", "reorder", "add_skill", "change_skill", "other")
NOT_GIVEN = "not_given"  # the writer's last line was not exactly one of TRY_KINDS
CLAIMED_KINDS = (*TRY_KINDS, NOT_GIVEN)
SHAPE_KEYS = ("files_added", "files_removed", "rule_added", "rule_removed", "sections_added", "sections_removed",
              "moved", "skills_added", "skills_changed", "skills_removed", "binary", "cut")
MAX_TARGETS = 3  # a try's target slices: at most the three practice slices it gained most on
CHECK_LABELS = ("better", "worse", "within_noise")
REPEAT_KIND_TIMES = 2  # the new skip rule: this many earlier tries of the kind on the slices made no clear difference
MAX_CLAIM_CHARS = 4096  # only the final message's tail is looked at
HUNK_RX = re.compile(r"@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@")


def claimed_kind(text) -> str:
    """The writer's claimed kind: the last non-blank line of its final message, which must be exactly one of TRY_KINDS
    (spaces and backticks around it and the case aside). Anything else (free text, two words, an unknown word, no
    message) is NOT_GIVEN. Only the fixed word is ever kept; the message itself never is."""
    if not isinstance(text, str):
        return NOT_GIVEN
    lines = [line for line in text[-MAX_CLAIM_CHARS:].splitlines() if line.strip()]
    if not lines:
        return NOT_GIVEN
    word = lines[-1].strip().strip("`").strip().lower()
    return word if word in TRY_KINDS else NOT_GIVEN


def _skill_path(path: str) -> bool:
    return path.startswith(SKILLS) and len(path) > len(SKILLS)


def edit_shape(name_status: Iterable[tuple[str, str]], numstat: Iterable[tuple[int | None, int | None, str]],
               diff: str | None, complete: bool) -> dict[str, int]:
    """The edit as counts only (SHAPE_KEYS), from `git diff --name-status`, `--numstat` and `-U0` of harness/ between a
    version and its parent: files added and removed; for the rule files (harness/ outside skills/) the non-blank lines
    added and removed, the section headings among them (a line starting with #) and the lines that only moved (the same
    text both removed and added); skill files added, changed and removed; binary files; and `cut` when git's diff output
    was not complete. Paths are read to sort the counts and never returned."""
    shape = dict.fromkeys(SHAPE_KEYS, 0)
    for status, path in name_status:
        if not (isinstance(path, str) and path.startswith(HARNESS)):
            continue
        skill = _skill_path(path)
        if status == "A":
            shape["files_added"] += 1
            shape["skills_added"] += skill
        elif status == "D":
            shape["files_removed"] += 1
            shape["skills_removed"] += skill
        elif skill:
            shape["skills_changed"] += 1
    shape["binary"] = sum(1 for added, deleted, path in numstat
                          if isinstance(path, str) and path.startswith(HARNESS) and (added is None or deleted is None))
    added: Counter = Counter()
    removed: Counter = Counter()
    old = path = None
    minus = plus = 0
    for line in (diff or "").split("\n"):  # git's line ends only (form feeds, U+2028 and the like are line content)
        line = line[:-1] if line.endswith("\r") else line
        if minus or plus:  # inside a hunk (-U0: its removed, then its added lines, and "\ No newline" notes)
            side = None
            if line.startswith("-") and minus:
                minus -= 1
                side = removed
            elif line.startswith("+") and plus:
                plus -= 1
                side = added
            elif line.startswith("\\"):
                continue
            else:
                minus = plus = 0  # not the hunk's shape: read it as a header line below
            if side is not None:
                text = line[1:].strip()
                if text and path is not None and path.startswith(HARNESS) and not _skill_path(path):
                    side[text] += 1
                continue
        if line.startswith("diff --git "):
            old = path = None
        elif line.startswith("--- "):
            old = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else old
        else:
            m = HUNK_RX.match(line)
            if m:
                minus = int(m.group(1)) if m.group(1) is not None else 1
                plus = int(m.group(2)) if m.group(2) is not None else 1
    shape["rule_added"], shape["rule_removed"] = sum(added.values()), sum(removed.values())
    shape["sections_added"] = sum(n for text, n in added.items() if text.startswith("#"))
    shape["sections_removed"] = sum(n for text, n in removed.items() if text.startswith("#"))
    shape["moved"] = sum((added & removed).values())
    shape["cut"] = 0 if complete else 1
    return shape


def derive_kind(shape: Mapping[str, int] | None) -> str | None:
    """The kind worked out from the edit's counts (None without counts). Rule lines and skill files changed together, a
    binary file, a cut diff or no non-blank change at all: other. Skill files only: add_skill when every one is new,
    else change_skill. Rule lines only: reorder when every added and removed line only moved, add_rule with nothing
    removed, delete_rule with nothing added, else change_rule."""
    if not isinstance(shape, Mapping) or set(shape) != set(SHAPE_KEYS):
        return None
    if shape["binary"] or shape["cut"]:
        return "other"
    a, r, moved = shape["rule_added"], shape["rule_removed"], shape["moved"]
    skills = shape["skills_added"] + shape["skills_changed"] + shape["skills_removed"]
    if (a or r) and skills:
        return "other"
    if skills:
        return "add_skill" if shape["skills_added"] == skills else "change_skill"
    if not (a or r):
        return "other"
    if a == r == moved:
        return "reorder"
    if not r:
        return "add_rule"
    if not a:
        return "delete_rule"
    return "change_rule"


def target_slices(practice: Mapping[str, float] | None, parent: Mapping[str, float] | None,
                  direction: str) -> list[str]:
    """A try's target slices, from PRACTICE results only: the slices both versions report on which the version gained
    over its parent (by more than TIE_TOLERANCE, in the loop's direction), at most MAX_TARGETS of the largest gains
    (ties by name), sorted by name. No slices, or no parent slices: none."""
    if direction not in DIRECTIONS:
        raise LoopError("The direction is not max or min.")
    if not practice or not parent:
        return []
    sign = -1.0 if direction == "min" else 1.0
    gains = [(sign * (float(practice[name]) - float(parent[name])), name) for name in practice if name in parent]
    best = sorted((g for g in gains if g[0] > TIE_TOLERANCE and math.isfinite(g[0])), key=lambda g: (-g[0], g[1]))
    return sorted(name for _gain, name in best[:MAX_TARGETS])


def check_label(candidate: float, parent: float, parent_runs: int, dev_reruns: Sequence[float], *, margin: float,
                direction: str) -> str | None:
    """Better, worse or within the noise on the CHECK items: the candidate's mean check item score against its parent's,
    with the bar max(fixed margin, 2·σ_run·sqrt(1 + 1/k)): σ_run is the sd of the K setup re-runs' means (the noise
    floor's own σ_run) and k the parent's runs (K for a start version, 1 for a candidate; the candidate is one run).
    None when it can't be judged (fewer than two re-runs, a number that is not finite)."""
    try:
        reruns = _finite(dev_reruns, "a re-run")
        values = _finite((candidate, parent), "a check score")
    except LoopError:
        return None
    if len(reruns) < 2 or not _is_int(parent_runs, 1, 1000) or not _is_num(margin, 1e-9, 1e9) \
            or direction not in DIRECTIONS:
        return None
    bar = max(margin, 2 * statistics.stdev(reruns) * math.sqrt(1 + 1 / parent_runs))
    diff = (values[0] - values[1]) * (1.0 if direction == "max" else -1.0)
    return "better" if diff > bar else "worse" if diff < -bar else "within_noise"


def gate_repeat_kind(derived: str | None, targets: Sequence[str],
                     history: Iterable[tuple[str | None, Sequence[str], str | None]], *, check_words: str) -> GateResult:
    """The new skip rule: a try whose DERIVED kind and target slices are those of at least REPEAT_KIND_TIMES earlier
    tries that each made no clear difference on the check items (`history`: (derived kind, target slices, check label)
    of the run's earlier versions) is skipped: not scored on the check items, and not a turn-down. A try with no derived
    kind or no target slice is never skipped by this rule (there is nothing to compare it by)."""
    same = 0
    if derived in TRY_KINDS and targets:
        same = sum(1 for kind, slices, label in history
                   if kind == derived and sorted(slices) == sorted(targets) and label == "within_noise")
    if same >= REPEAT_KIND_TIMES:
        return GateResult("repeat_kind", False,
                          f"Skipped: too like {same} earlier tries that made no clear difference on the {check_words}",
                          True, {"earlier": same})  # (skipped: not scored on the check items, not a gate turn-down)
    return GateResult("repeat_kind", True, "Not a repeat of a kind that made no clear difference",
                      numbers={"earlier": same})


# --- 5.2 D3: shadow (plan §6): a non-inferiority test on fresh items, declared and sized before it starts ---------------
SHADOW_MARGIN = 0.03  # the default margin on the loop's own score (the user, 2026-11-29)
SHADOW_COST_CAP_USD = 2.0  # the default cost cap per shadow (the user, 2026-11-29)
SHADOW_Z_ALPHA = 1.6448536269514722  # one-sided 5 %: "not worse by more than the margin"
SHADOW_Z_BETA = 0.8416212335729143  # 80 % power when the two versions are truly equal
SHADOW_MIN_ITEMS = 5  # never fewer, whatever the noise says (MIN_CHANGED's floor)


@dataclass(frozen=True)
class ShadowNoise:
    """The noise a shadow is sized from, known before it starts (the approved version's own unseen look): the sd of a
    paired per-item difference, and the run-to-run spread of a mean on the check items with their count."""
    sigma_item: float  # se_items * sqrt(items) of the noise-floor gate
    sigma_run: float
    dev_items: int


def shadow_noise(gates, dev_items: int) -> ShadowNoise | None:
    """The newest noise-floor gate's numbers of a version (its lineage appearance's gates), or None: no unseen look with
    its numbers, or numbers that are not finite where they must be."""
    if not isinstance(gates, (list, tuple)) or not _is_int(dev_items, 1, 10 ** 6):
        return None
    for gate in reversed(list(gates)):
        nums = gate.get("numbers") if isinstance(gate, Mapping) else None
        if not isinstance(gate, Mapping) or gate.get("gate") != "noise_floor" or not isinstance(nums, Mapping):
            continue
        se, items, run = nums.get("se_items"), nums.get("items"), nums.get("sigma_run")
        if not (_is_num(se, 0, 1e6) and _is_num(items, 1, 1e6) and _is_num(run, 0, 1e6)):
            return None
        return ShadowNoise(float(se) * math.sqrt(float(items)), float(run), int(dev_items))
    return None


def shadow_se(sigma_item: float, noise: ShadowNoise, n: int) -> float:
    """The standard error of a paired mean difference on n fresh items: the item part, and both single runs' spread
    moved to n items (as the noise floor's σ_run term: σ_run · sqrt(n_dev / n), twice)."""
    return math.sqrt(sigma_item ** 2 / n + 2 * noise.sigma_run ** 2 * noise.dev_items / n)


def shadow_items_needed(noise: ShadowNoise, margin: float) -> int:
    """How many fresh items the test needs to tell a version that is `margin` worse from one that is equal (one-sided
    5 %, 80 % power): n = ((z_a + z_b) · σ_total / margin)², σ_total² = σ_item² + 2 σ_run² n_dev, at least
    SHADOW_MIN_ITEMS. (The run term is on the safe side: a batch's seen spread already holds some of it, so this asks
    for a few more items than strictly needed, never fewer.)"""
    if not _is_num(margin, 1e-6, 1e6):
        raise LoopError("The shadow margin is not a positive number.")
    total = math.sqrt(noise.sigma_item ** 2 + 2 * noise.sigma_run ** 2 * noise.dev_items)
    n = math.ceil(((SHADOW_Z_ALPHA + SHADOW_Z_BETA) * total / margin) ** 2 - 1e-9)
    return max(SHADOW_MIN_ITEMS, n)


def shadow_t(df: int) -> float:
    """The one-sided 95 % Student-t value for `df` degrees of freedom (self-review 3: a small batch's own spread is an
    estimate, so z alone is too generous), by the Cornish-Fisher expansion around z (within 0.003 of the table from 4
    degrees of freedom up, the table below; z itself for a very large batch). Never below z."""
    if not isinstance(df, int) or df < 1:
        raise LoopError("The shadow test needs at least two items.")
    if df < 4:  # (the expansion is not close enough below 4: the table)
        return (6.313752, 2.919986, 2.353363)[df - 1]
    z = SHADOW_Z_ALPHA
    t = (z + (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2)
         + (3 * z ** 7 + 19 * z ** 5 + 17 * z ** 3 - 15 * z) / (384 * df ** 3))
    return max(z, t)


@dataclass(frozen=True)
class ShadowResult:
    items: int
    mean_diff: float  # the candidate minus the active version, on the loop's direction (positive: the candidate better)
    se: float
    lower: float  # the one-sided 95 % lower bound of mean_diff
    no_worse: bool  # lower >= -margin


def non_inferiority(candidate: Mapping[str, float], active: Mapping[str, float], *, margin: float, direction: str,
                    noise: ShadowNoise) -> ShadowResult:
    """The test declared before the shadow starts: the candidate passes when it is NOT WORSE than the active version by
    more than `margin`, i.e. the one-sided 95 % lower bound (Student t on n - 1) of the mean paired difference is at
    least -margin. The item
    sets must be the same (both versions scored on the same fresh batch). The spread is the larger of the one seen on
    these items and the one known before (a small batch that happens to agree never shrinks the bound)."""
    if set(candidate) != set(active) or len(candidate) < 2:
        raise LoopError("The shadow's two scorings are not of the same fresh items.")
    if direction not in DIRECTIONS or not _is_num(margin, 1e-6, 1e6):
        raise LoopError("The shadow test is not declared.")
    better = 1.0 if direction == "max" else -1.0  # (a gain is positive; the direction was checked above)
    diffs = _finite([better * (candidate[k] - active[k]) for k in sorted(candidate)], "a shadow score")
    n = len(diffs)
    mean = statistics.fmean(diffs)
    seen = statistics.stdev(diffs)
    se = shadow_se(max(seen, noise.sigma_item), noise, n)
    lower = mean - shadow_t(n - 1) * se
    return ShadowResult(n, mean, se, lower, lower >= -margin)


# --- 5.2 D4: the outer loop (plan §7): fixed advice from rules the inner loop already has --------------------------------
# The advice never changes a loop's data, grader or task: it is a fixed sentence with its numbers and suggested next moves
# from a fixed list, for the user. Each rule reuses one that exists: "little room" is D2's check-side noise rule
# (`check_label`) between the starting version and the best free check; "plateaued" is D2's check labels over the run's
# plateau N (the same N that stops the run); "above / below the band" is RG's `headroom()` (the loop page's headroom line
# calls the same function).
ADVICE = ("little_room", "plateaued", "above_band", "below_band",
          "unseen_worn")  # 5.2 D6: the looks reached the fresh-set number (look_state)
MOVES = ("new_input", "more_data", "relabel_data", "harder_task", "stop")
NEXT_ACTIONS = ("changed_input", "changed_data", "changed_task", "ran_again", "stopped", "nothing")
ADVICE_MOVES = {
    "little_room": ("harder_task", "new_input", "stop"),  # a free check already does as well: make the task harder
    "plateaued": ("new_input", "more_data", "relabel_data", "stop"),  # the writer's changes stopped making a difference
    "unseen_worn": ("more_data", "relabel_data", "stop"),  # 5.2 D6: the unseen items were looked at too often
}
BAND_MOVES = {  # by RG's headroom state (which side is "above" depends on the loop's direction)
    "little_room": ("harder_task", "stop"),  # near the best already
    "too_hard": ("new_input", "relabel_data", "more_data"),  # scores too little to show a gain
}


def best_free_check(scores: Sequence[float | None], direction: str) -> float | None:
    """The best of the free checks' check-item scores in the loop's direction (None: no check scored)."""
    if direction not in DIRECTIONS:
        raise LoopError("The direction is not max or min.")
    known = [float(s) for s in scores if s is not None and _is_num(s, -1e9, 1e9)]
    if not known:
        return None
    return max(known) if direction == "max" else min(known)


def little_room(baseline_check: float | None, best_free: float | None, dev_reruns: Sequence[float], *, reruns: int,
                margin: float, direction: str) -> bool:
    """"Little room": the starting version (its mean check-item score over its K re-runs) is within the noise of the best
    free check, by D2's own check-side rule (`check_label`: the bar max(margin, 2·σ_run·sqrt(1 + 1/K))). False when either
    is unknown or the noise can't be judged."""
    if baseline_check is None or best_free is None:
        return False
    return check_label(best_free, baseline_check, reruns, dev_reruns, margin=margin, direction=direction) \
        == "within_noise"


def plateaued(labels: Sequence[str | None], n: int) -> bool:
    """"Plateaued": the last `n` versions scored on the check items (D2's check labels, oldest first) were all within the
    noise there. `n` is the run's plateau (the launch's, from loop.json's budget by default), the same N that stops the
    run after N turn-downs in a row. Fewer than `n` judged versions: not yet."""
    if not _is_int(n, 1, 1000):
        return False
    judged = [label for label in labels if label is not None]
    return len(judged) >= n and all(label == "within_noise" for label in judged[-n:])


def band_side(found: Headroom | None) -> str | None:
    """"Above the band" / "Below the band" from RG's headroom (one rule, both callers): above when the share is over the
    band's top, below when under its bottom, None inside it or when unknown."""
    if found is None or found.state == "inside":
        return None
    return "above_band" if found.share > found.high else "below_band"


def advice_moves(sentence: str, band_state: str | None = None) -> tuple[str, ...]:
    """The suggested next moves of one advice sentence, from MOVES only (a band sentence's by RG's headroom state)."""
    if sentence in ("above_band", "below_band"):
        return BAND_MOVES[band_state]
    return ADVICE_MOVES[sentence]


# --- 5.2 D6: unseen-set hygiene (plan §9) ----------------------------------------------------------------------------------
# Every look at the unseen items (D3's look accounting: each unseen scoring by a run, each of its R repeats, and each A/B
# scoring) lets the loop fit them a little. The loop page warns at about half the unseen items' number of looks and asks
# for a fresh set at that number. "Fresh set needed" never blocks anything on its own: it is a card line and an advice.
LOOK_STATES = ("ok", "warn", "fresh_set_needed")


def look_limits(n_unseen: int, override: tuple[int, int] | None = None) -> tuple[int, int]:
    """(warn at, fresh set at) in looks: loop.json's `look_limits` when given, else sized to the unseen set: ceil(n / 2)
    and n (the calendar's 12 days: 6 and 12; an odd 5: 3 and 5)."""
    if override is not None:
        return int(override[0]), int(override[1])
    if not _is_int(n_unseen, 1, 10 ** 6):
        raise LoopError("The unseen item count is not a whole number in range.")
    return math.ceil(n_unseen / 2), n_unseen


def look_state(looks: int, warn_at: int, fresh_at: int) -> str:
    """The fixed word for `looks` against the two limits: fresh_set_needed at fresh_at or more, warn at warn_at or more,
    else ok."""
    if looks >= fresh_at:
        return "fresh_set_needed"
    if looks >= warn_at:
        return "warn"
    return "ok"


# 5.2 FX1 (the user's decision 3, 2026-12-02; D9 red team way 1): a HARD cap on unseen looks per grader pin. Every unseen
# scoring is a fresh draw of the noise, and the noise floor's bar is set for one comparison, so enough tries (or decoys the
# grader can't tell apart) win a card by luck. The cap is D6's own fresh-set number (look_limits' second value: the unseen
# item count by default, loop.json's look_limits.fresh_set when given), the point where the warning already says the set
# is worn. A scoring starts only when ALL its runs fit (looks + runs <= cap): past it, no unseen scoring and no new card
# for that pin. The unseen items live in the pin's immutable/, so a fresh set is a re-pin (a new pin hash, a new count).
# 5.2 DF-A (plain words): the agreed stop sentence, with the loop's own noun ("items" when none is known)
UNSEEN_USED_UP = ("The unseen {noun} have been scored as often as they safely can be. A fresh set of unseen {noun} is "
                  "needed to go on")


def used_up_words(noun: str | None = None) -> str:
    """5.2 DF-A: the "used up" sentence with the loop's plural noun (`items` when none is known)."""
    return UNSEEN_USED_UP.format(noun=noun or "items")


def unseen_cap(n_unseen: int, override: tuple[int, int] | None = None) -> int:
    """The most unseen looks one grader pin may take: D6's fresh-set number (look_limits)."""
    return look_limits(n_unseen, override)[1]


def unseen_room(looks: int, runs: int, cap: int) -> bool:
    """Whether an unseen scoring of `runs` runs (each a look) may start with `looks` already taken under the pin: only
    when every run fits under the cap, so the count never passes it."""
    return int(looks) + int(runs) <= int(cap)


# FX1 fix round (review E2): "used up" only when no look is left; otherwise how many are left and what a try needs
UNSEEN_SHORT = "Not enough unseen looks left for another try"


def unseen_words(looks: int, cap: int, need: str, noun: str | None = None) -> str:
    """Why an unseen scoring cannot start: at 0 left, the fixed "used up" line with the count; with looks left, how many
    and `need` (what the refused step needs, for example "a try needs 3")."""
    left = max(0, int(cap) - int(looks))
    if left == 0:
        return used_up_words(noun)  # 5.2 DF-A: the agreed sentence (the count is on the room line)
    return f"{UNSEEN_SHORT} ({left} left; {need})"


def unseen_tries(looks: int, cap: int, repeats: int, reused: bool = False) -> int:
    """How many tries a new run could still score on the unseen items under the pin: what is left after its setup's own
    R runs, in whole tries of R runs each (review E3). 5.2 BR: a setup that reuses the start version's stored unseen
    scores (`reused`) takes no look, so every look left goes to tries."""
    left = int(cap) - int(looks) - (0 if reused else int(repeats))
    return left // int(repeats) if left > 0 else 0


def launch_looks(repeats: int, reused: bool = False) -> int:
    """5.2 BR: the unseen looks a launch must have room for: its setup's R runs (none when the setup reuses the start
    version's stored scores) and one try's R."""
    return int(repeats) if reused else 2 * int(repeats)


def dataset_reason(reported: str | None, moved_from_unseen: int | None, new_items: int | None) -> str:
    """Why a dataset version changed, one of loops.DATASET_REASONS: the grader's own reason when it sent one, else read
    from its counts (former unseen items moved: split_moved; items added: items_added), else unknown."""
    if reported is not None:
        return reported
    if moved_from_unseen:
        return "split_moved"
    if new_items:
        return "items_added"
    return "unknown"


# --- 5.2 D5: richer gates, weakness groups and A/B (plan §8) -------------------------------------------------------------
# The new gates run after the noise floor (and the paired gate and the item check) and before the card, on the same eval
# files: no model call. Slices are the loop's DECLARED slices only (loops.read_eval_file drops any other), named by their
# 1-based index in loop.json's list here: a slice's name never reaches a reason, a number or the lineage (plan §11); the
# wiring puts the name back in a reason at privacy off only.
SLICE_SIGMAS = 2.0  # the slice guard's z for ONE slice, as the noise floor's 2 sigma (one-sided: about 2.3 % by luck)
# 5.2 D5 fix round (M3): with m declared slices, each is held to z_m = the normal quantile at 1 - (1 - Phi(2)) / m
# (Bonferroni for the family), so a candidate that changed nothing trips the guard on SOME slice about as often as one
# slice at 2 sigma would (about 2.3 %): z_1 = 2, z_3 ~ 2.43, z_24 ~ 3.11.
SLICE_ONE_RATE = 1.0 - statistics.NormalDist().cdf(SLICE_SIGMAS)
SLICE_MIN_ITEMS = 5  # under 5 unseen items a slice is "too small to judge": the noise floor's MIN_CHANGED floor (as
#                      the paired gate's and shadow's), where one item moves a 0-1 slice score by 0.2 or more
SLICE_STATES = ("ok", "worse", "too_small", "no_count", "not_measured")
COST_SIGMAS = 3.0  # the cost and quality rule's larger bar: max(1.5 margin, 3 sigma) in place of max(margin, 2 sigma)
COST_MARGIN_FACTOR = 1.5  # fix round (M4): so the larger bar beats the noise floor's even where the margin binds
AB_SPLITS = ("dev", "holdout")  # A/B: the check or the unseen items (see ab_judgement)
AB_COST_CAP_USD = 2.0  # A/B's default cost cap (the shadow's default: the user, 2026-11-29)
AB_REPEATS = 1  # A/B scores each version once on the split's items


def noise_label(improvement: float, bar: float) -> str:
    """Better, worse or within the noise: an improvement (signed so that better is positive) against its bar. One rule for
    every caller: the runner's unseen judgement and A/B's answer."""
    return "better" if improvement > bar else "worse" if improvement < -bar else "within_noise"


@dataclass(frozen=True)
class SliceCheck:
    index: int  # 1-based, in loop.json's list
    state: str  # SLICE_STATES
    drop: float | None = None  # how much worse the candidate is on the slice (positive: worse), in the loop's direction
    allowed: float | None = None  # max(the set amount, z_m x sigma)
    sigma: float | None = None  # the sigma judged with: max(scale x the check re-runs' sigma, the item-sampling SE)
    items: int | None = None


def slice_sigmas(runs: Sequence[Mapping[str, float]], names: Sequence[str]) -> dict[str, float | None]:
    """Each declared slice's sigma: the sample sd of its score over the setup's K check re-runs (the check items only, as
    the noise floor's sigma_run), from the runs that report it; None with fewer than two such runs or a value that is
    not finite."""
    out: dict[str, float | None] = {}
    for name in names:
        values = [run[name] for run in runs if isinstance(run, Mapping) and name in run]
        try:
            values = _finite(values, "a slice")
        except LoopError:
            out[name] = None
            continue
        out[name] = statistics.stdev(values) if len(values) >= 2 else None
    return out


def slice_scale(dev_items: int, unseen_items: int, repeats: int = 1) -> float:
    """5.2 D5 review 1: what moves a slice's check-side per-run sigma to the spread of the DIFFERENCE of two unseen
    scorings (the candidate's and the active version's): sqrt(2) for the two independent scorings (the noise floor's
    "factor 2" on sigma_run^2), sqrt(n_dev / n_unseen) for the split sizes (a slice is taken to be the same share of
    both) and 1/sqrt(R) for R-averaged scores. scaled_run_sigma's own rule, times sqrt(2)."""
    return math.sqrt(2.0) * scaled_run_sigma(1.0, dev_items, unseen_items, repeats)


def slice_z(declared: int) -> float:
    """5.2 D5 fix round (M3): the z each of `declared` slices is held to, so that over the whole family a candidate that
    changed nothing trips the guard about as often as one slice at SLICE_SIGMAS (Bonferroni): the normal quantile at
    1 - SLICE_ONE_RATE / declared. 2.0 for one slice."""
    if not isinstance(declared, int) or isinstance(declared, bool) or declared < 1:
        raise LoopError("The number of declared slices is not a positive whole number.")
    if declared == 1:
        return SLICE_SIGMAS
    return statistics.NormalDist().inv_cdf(1.0 - SLICE_ONE_RATE / declared)


def slice_item_se(score: float, items: int) -> float:
    """The item-sampling SE of a slice's score from its item count, sqrt(p(1-p)/n), on 0-1 scores (p the active
    version's slice score on the unseen items); 0 for a score outside 0-1 (not a share, so no such bound is known)."""
    if not 0.0 <= score <= 1.0:
        return 0.0
    return math.sqrt(score * (1.0 - score) / items)


def _better_sign(direction: str) -> float:
    """+1 when higher is better (max), -1 when lower is (min): the D5 slice rules' one sign."""
    return -1.0 if direction == "min" else 1.0


def slice_checks(candidate: Mapping[str, float], parent: Mapping[str, float], sigmas: Mapping[str, float | None], *,
                 names: Sequence[str], margin: float, direction: str,
                 items: Mapping[str, int] | None = None, scale: float = 1.0) -> list[SliceCheck]:
    """Each declared slice, judged: not measured (either version lacks it, or its sigma is unknown), not judged (the
    grader sent no item count for it: `slice_items` is required with declared slices), too small to judge (fewer than
    SLICE_MIN_ITEMS items), worse (it dropped by more than max(margin, z_m x sigma)) or ok. Never blocks unless worse.
    sigma = max(scale x the check re-runs' sigma, the item-sampling SE sqrt(p(1-p)/n)): `scale` moves a check-side
    per-run sigma to the difference of two unseen scorings (the runner's slice_scale: sqrt(2) for the two scorings, the
    split sizes, 1/sqrt(R)); the SE keeps a slice whose re-runs agreed by luck from a margin-only allowance. z_m is
    slice_z(the number of declared slices)."""
    if direction not in DIRECTIONS:
        raise LoopError("The direction is not max or min.")
    if not _is_num(margin, 1e-9, 1e9):
        raise LoopError("The slice margin is not a positive number.")
    if not _is_num(scale, 1e-9, 1e6):
        raise LoopError("The slice noise scale is not a positive number.")
    sign = _better_sign(direction)
    z = slice_z(len(names)) if names else SLICE_SIGMAS
    out = []
    for index, name in enumerate(names, 1):
        sigma = sigmas.get(name)
        count = items.get(name) if items is not None else None
        if name not in candidate or name not in parent \
                or not all(_is_num(v, -1e9, 1e9) for v in (candidate[name], parent[name], sigma)):  # None: not a number
            out.append(SliceCheck(index, "not_measured", sigma=sigma, items=count))
            continue
        if count is None:
            out.append(SliceCheck(index, "no_count", sigma=sigma))
            continue
        if count < SLICE_MIN_ITEMS:
            out.append(SliceCheck(index, "too_small", sigma=sigma, items=count))
            continue
        judged = max(float(scale) * float(sigma), slice_item_se(float(parent[name]), count))
        drop = sign * (float(parent[name]) - float(candidate[name]))
        allowed = max(margin, z * judged)
        out.append(SliceCheck(index, "worse" if drop > allowed else "ok", drop, allowed, judged, count))
    return out


def gate_slice_guard(candidate: Mapping[str, float], parent: Mapping[str, float], sigmas: Mapping[str, float | None], *,
                     names: Sequence[str], margin: float, direction: str,
                     items: Mapping[str, int] | None = None, scale: float = 1.0) -> GateResult:
    """The slice guard: no declared slice may get worse by more than max(the set amount, z_m sigma of that slice), see
    slice_checks. The reason names the slice by its index ("slice 2 of 5") and gives the drop and the allowance; the
    slice that is furthest past its allowance is the one named. A slice too small to judge, with no item count, or not
    measured never blocks. A loop that declares no slice passes with nothing judged."""
    try:
        checks = slice_checks(candidate, parent, sigmas, names=names, margin=margin, direction=direction, items=items,
                              scale=scale)
    except LoopError as exc:
        return GateResult("slice_guard", False, f"Could not judge: {str(exc).rstrip('.').lower()}")
    total = len(checks)
    counts = Counter(c.state for c in checks)
    numbers = {"slices": total, "judged": counts["ok"] + counts["worse"], "too_small": counts["too_small"],
               "no_count": counts["no_count"], "not_measured": counts["not_measured"], "worse": counts["worse"]}
    if total:
        numbers["z"] = slice_z(total)
    worse = [c for c in checks if c.state == "worse"]
    if worse:
        worst = max(worse, key=lambda c: (c.drop - c.allowed, -c.index))
        numbers.update(slice=worst.index, drop=worst.drop, allowed=worst.allowed)
        return GateResult("slice_guard", False, f"Made slice {worst.index} of {total} worse by {worst.drop:.3f} "
                                                f"(allowed {worst.allowed:.3f})", numbers=numbers)
    small = f", {counts['too_small']} too small to judge (under {SLICE_MIN_ITEMS} items)" if counts["too_small"] else ""
    uncounted = f", {counts['no_count']} not judged (no item count)" if counts["no_count"] else ""
    return GateResult("slice_guard", True, f"No declared slice got worse past its allowance "
                                           f"({numbers['judged']} of {total} judged{small}{uncounted})", numbers=numbers)


def weakness(slices: Mapping[str, float] | None, *, names: Sequence[str], margin: float, direction: str) -> dict | None:
    """A version's weakness groups: its declared slices' scores, weakest first, and how many are weak, i.e. worse than
    the average of its own declared slice scores by more than the set amount ("weakest: 3 of 12 slices"). Measured
    against the version's own slice average (not its primary score) so that slices on another scale than the primary
    still compare. Indexes only (1-based in loop.json's list). None when no declared slice was scored."""
    if direction not in DIRECTIONS:
        raise LoopError("The direction is not max or min.")
    if not slices:
        return None
    scored = [(i, float(slices[n])) for i, n in enumerate(names, 1) if n in slices and _is_num(slices[n], -1e9, 1e9)]
    if not scored:
        return None
    sign = _better_sign(direction)
    mean = statistics.fmean(v for _i, v in scored)
    rows = sorted(({"slice": i, "score": v, "gap": sign * (mean - v)} for i, v in scored),
                  key=lambda r: (-r["gap"], r["slice"]))
    return {"weak": sum(1 for r in rows if r["gap"] > margin), "of": len(names), "scored": len(rows), "mean": mean,
            "rows": rows}


def _share_words(share: float) -> str:
    return f"{share * 100:.0f}%"


def gate_cost_quality(candidate_cost: float | None, parent_cost: float | None, *, improvement: float, sigma: float,
                      margin: float, share: float) -> GateResult:
    """The cost and quality rule: a candidate whose cost per run (one eval run on the unseen items) is over its parent's
    by more than `share` needs a gain past a LARGER bar, max(1.5 x margin, COST_SIGMAS x sigma) with the noise floor's
    own sigma, in place of the noise floor's max(margin, 2 sigma): larger on both terms, so it is larger even where the
    margin binds (fix round M4). Why 3 sigma: the noise floor's 2 sigma lets about 2.3 % of
    no-gain candidates through by luck; at 3 sigma about 0.13 % do, so a version that costs more on every run from now
    on is kept only on strong evidence that it is better, and the step is fixed (no new knob). A cost not known for both
    versions (a record from before D5, or a grader that wrote none) is not compared, and never blocks."""
    numbers: dict = {"share": share}
    if candidate_cost is None or parent_cost is None or not _is_num(candidate_cost, 0, 1e9) \
            or not _is_num(parent_cost, 0, 1e9):
        return GateResult("cost_quality", True, "Cost per run not known for both versions: not compared",
                          numbers=numbers)
    numbers.update(candidate_cost=candidate_cost, parent_cost=parent_cost)
    if parent_cost > 0:
        numbers["cost_ratio"] = candidate_cost / parent_cost
    if candidate_cost <= parent_cost * (1 + share):
        return GateResult("cost_quality", True, f"Cost per run within {_share_words(share)} of its parent's",
                          numbers=numbers)
    more = (f"{(candidate_cost / parent_cost - 1) * 100:.0f}% more per run than its parent"
            if parent_cost > 0 else f"${candidate_cost:.4f} per run, its parent $0")
    bar = max(COST_MARGIN_FACTOR * margin, COST_SIGMAS * sigma) if _is_num(sigma, 0, 1e9) else math.inf
    numbers["cost_bar"] = bar if math.isfinite(bar) else 1e15
    numbers["improvement"] = improvement
    if improvement > bar:
        return GateResult("cost_quality", True, f"Costs {more} (allowed {_share_words(share)}), and better by "
                                                f"{improvement:.3f}, past the larger bar ({bar:.3f})", numbers=numbers)
    return GateResult("cost_quality", False, f"Costs {more} (allowed {_share_words(share)}): needs a gain over "
                                             f"{bar:.3f}, got {improvement:.3f}", numbers=numbers)


def ab_judgement(a: Mapping[str, float], b: Mapping[str, float], *, sigma_run: float, dev_items: int, margin: float,
                 direction: str, repeats: int = AB_REPEATS) -> dict:
    """A/B: version B against version A, both scored on the same items of one split. The noise floor's own bar and the
    one label rule (`noise_label`): improvement = the mean paired difference B - A (signed so that better is positive),
    bar = max(margin, 2 sigma), sigma = sqrt(SE_items^2 + 2 sigma_run_scaled^2), sigma_run_scaled = sigma_run x
    sqrt(n_dev / n) / sqrt(R). sigma_run is the check re-runs' spread the loop already measured (a noise-floor gate's
    numbers), so on the check items (n = n_dev) it is not moved at all. It IS `noise_floor` (A as the parent, B as the
    candidate): the measured spread goes in as two stand-in re-runs whose sample sd is sigma_run, so the bar can never
    drift from the gates' own."""
    if not _is_num(sigma_run, 0, 1e9):
        raise LoopError("The A/B's noise is not known.")
    if set(a) != set(b) or len(a) < 2:
        raise LoopError("The two versions were not scored on the same items.")
    stand_in = [0.0, float(sigma_run) * math.sqrt(2.0)]  # statistics.stdev of these two is sigma_run
    nf = noise_floor(a, b, stand_in, dev_items=dev_items, margin=margin, direction=direction, repeats=repeats)
    return {"items": nf.items, "improvement": nf.improvement, "bar": nf.bar, "se_items": nf.se_items,
            "sigma_run": float(sigma_run), "sigma": nf.sigma, "label": noise_label(nf.improvement, nf.bar)}
