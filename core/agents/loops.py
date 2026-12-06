"""Stage 5.1 C4: the pure parts of a self-improvement loop (docs/v5-stage5-1-plan.md §5, §7, §6.3 step 2).

Nothing here starts a process of its own. Git is injected (a callable `git(cwd, args) -> result` with `.code` and `.out`,
like launcher.GitRunner), and the runner (C5a/C5b) decides when each piece runs. The pieces:

- `parse_loop_spec`: the strict `loop.json` parser (like launcher.parse_template: unknown keys, duplicates, NaN refused).
- `tree_hash_*`: the sha256 tree hash (sorted relative POSIX path, NUL, sha256 hex of the content, NUL), used for
  `harness/` and for the grader (`immutable/` + `loop.json`); `HarnessVersion` maps a git commit to a harness tree hash.
- `export_grader`: the frozen grader's export at a pinned commit, with the C0 (c) refusals (non-regular files, unsafe
  paths, `export-` attributes), every exported file written from `git cat-file --batch` (SG: no filter or attribute
  of the repo ever runs) and checked against its committed blob id, read-only, hashed, compared with the stored hash and deleted afterwards.
- `read_eval_file`: the allowlisted eval JSON (numbers and names only).
- `harness_line_counts`: the size budget's line counts (it reads files, so it stays here). The pure gates and the noise
  maths (`gate_*`, RG's `headroom()`, `smallest_visible_gain()` and the paired gate) moved to `loop_gates.py` (5.2 D1).
- RG (readable gains): the `headroom` band of loop.json.
- `SPARSE_PATTERNS`, `PROPOSER_ALLOW`, `proposer_denies`: the proposer's sparse checkout and permission rules as data.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import statistics
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping, Sequence

# --- errors ---------------------------------------------------------------------------------------------------------------
class LoopError(ValueError):
    """A refusal with a plain-words message (safe to show: it never quotes the refused input)."""


class ExportError(LoopError):
    """The grader export was refused or failed; the export folder is already deleted."""


# --- loop.json (plan §5) --------------------------------------------------------------------------------------------------
MAX_SPEC_BYTES = 16 * 1024
SPLITS = ("train", "dev", "holdout")
RUNGS = ("5A", "5B")
DIRECTIONS = ("max", "min")
# The models a loop may name (proposer and eval). A short allowlist, not a pattern: a loop can't name a model nobody chose.
LOOP_MODELS = frozenset({"haiku", "sonnet", "opus", "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"})
BASELINE_INITIAL = "initial"  # "the loop repo's first commit" (the template can't name its own commit)
SPEC_KEYS = frozenset({"name", "goal", "item_noun", "item_noun_plural", "primary", "direction", "baseline", "splits",
                       "rung", "budgets", "models", "best_of", "runs_candidate_code", "headroom", "shadow",
                       "ceiling_checks", "slices", "slice_margin", "cost_share", "look_limits", "default_repeats"})
SPEC_OPTIONAL = frozenset({"item_noun_plural", "best_of", "headroom", "shadow", "ceiling_checks", "slices",
                           "slice_margin", "cost_share", "look_limits", "default_repeats"})
REPEATS_LIMIT = 3  # RG/DR: runs per candidate on the unseen items, 1 to 3 (loop_gates.MAX_REPEATS is this same value)
# 5.2 DR: `default_repeats`, how many runs per version the launch dialog starts at (1 to REPEATS_LIMIT, which loop_gates.MAX_REPEATS is bound to; absent: 1).
# 5.2 D4 (plan §7): `ceiling_checks`, a list of 1 to CEILING_MAX distinct snake_case names: free, no-AI predictors the
# frozen grader has built in (for the calendar "copy last week" and a rule-only scheduler; for the tests loop its baseline
# and plain suites). The grader contract for one: `eval.py --ceiling NAME --split dev --repeat 1` with the usual
# --harness, --out and --data, scoring the check items with that predictor only and writing the usual eval file with
# `model_calls` 0 and `cost_usd` 0 (a file that says otherwise is "not free" and not used). A loop without the key has
# none and runs as before. The names are the user's, chosen once in loop.json: the lineage keeps the check's index only,
# and the answers show a name at privacy off only.
CEILING_MAX = 4
CEILING_ARG = "--ceiling"
# 5.2 D5 (plan §8): `slices`, a list of 1 to SLICES_MAX distinct snake_case names: the loop's declared slices, chosen once
# by the user at setup. When an eval file is read, a slice it reports that the list does not name is dropped and counted
# ("2 undeclared slices ignored"), so neither a grader run nor the writer can ever add one. A loop without the key keeps
# every slice its grader reports, as before D5 (they feed only D2's target slices; the slice guard and the weakness
# groups need the list). SLICES_MAX: the eval file's own cap on names (MAX_NAMES, 64) is far more than a person can
# choose and read; 24 keeps the weakness list one screen and the gate's numbers small.
# The grader contract for a loop that declares slices (D5 fix round, M3): each run's `slices` gives every declared
# slice's score (0-1 scores, so the guard can floor its noise with the item-sampling SE sqrt(p(1-p)/n)), and
# `slice_items` gives every declared slice's unseen item count. A declared slice with no count is "not judged (no item
# count)" and never blocks; one under loop_gates.SLICE_MIN_ITEMS (5) items is "too small to judge" and never blocks.
# `slice_margin` (default SLICE_MARGIN_DEFAULT): the slice guard's set amount, the floor of max(set amount, z sigma) a
# slice may drop by (z: loop_gates.slice_z, 2 for one slice, larger with more slices so the family's luck stays one
# slice's). `cost_share` (default COST_SHARE_DEFAULT): how much more per run a candidate may cost than its
# parent before it needs the larger bar (loop_gates.gate_cost_quality).
SLICES_MAX = 24
SLICE_MARGIN_DEFAULT = 0.05
SLICE_MARGIN_BOUNDS = (0.001, 0.5)
COST_SHARE_DEFAULT = 0.2
COST_SHARE_BOUNDS = (0.0, 10.0)
# 5.2 D3 (plan §6): a loop with fresh items declares them: {"items": N, "batches": K}. The grader then scores batch B
# (1..K, N items each, disjoint from every other split and batch) with `--split shadow --batch B`. A loop without the
# key (a bank, such as the tests loop) has no fresh items: no shadow, and its go-live card says so.
# The grader contract for a shadow batch: it writes its running cost to --out while it runs (`cost_usd`, and the items
# scored so far under runs[0].items), so the collector can stop it at the cost cap. A grader that writes only at its
# end is stopped on a time estimate instead (loop_wiring.SHADOW_ITEM_S per item).
SHADOW_SPLIT = "shadow"
SHADOW_BOUNDS = {"items": (2, 5000), "batches": (1, 100_000)}
# 5.2 D3q: the shadow block may also carry its own `margin` (a number in SHADOW_MARGIN_BOUNDS), used in place of
# loop_gates.SHADOW_MARGIN (the calendar's: 0.05, the user 2026-11-30). Nothing else may be in the block.
SHADOW_MARGIN_BOUNDS = (0.01, 0.5)
# 5.2 D3q (M1): the frozen grader's fresh items are counted by `immutable/shadow/manifest.json`, exactly
# {"format": 1, "days": <count>} (counts only), read from the pinned commit; batch B needs B x items of them.
SHADOW_FOLDER = "immutable/shadow"
SHADOW_MANIFEST = SHADOW_FOLDER + "/manifest.json"
SHADOW_MANIFEST_MAX = 4096  # bytes: a manifest is two small numbers
# 5.2 D6 (plan §9): `look_limits`, {"warn": W, "fresh_set": F}: when the loop page warns that the unseen items are being
# fitted (W looks) and asks for a fresh set (F looks). Optional: the defaults are sized to the unseen set
# (loop_gates.look_limits: ceil(n / 2) and n; for the calendar's 12 days, 6 and 12). Bounds: 1 <= W < F <= LOOK_LIMIT_MAX.
# A look is D3's look accounting unchanged: every unseen scoring by a run (each of its R repeats) or an A/B.
LOOK_LIMIT_MAX = 100_000
# RG: the band of the baseline's mean check-item score inside which a loop has room to show a gain (a warning only)
HEADROOM_DEFAULT = (0.3, 0.7)
# name -> (kind, low, high, default). The gates' defaults (plan §7) and the runner's stops (plan §6.5, Q3).
BUDGETS: dict[str, tuple[type, float, float, float]] = {
    "iterations": (int, 1, 50, 10),
    "plateau": (int, 1, 20, 4),
    "cost_cap_usd": (float, 0.5, 200.0, 8.0),
    "max_file_lines": (int, 20, 2000, 400),
    "max_total_lines": (int, 50, 10000, 1500),
    "max_patch_lines": (int, 1, 1000, 40),
    "max_files": (int, 1, 5000, 200),  # fix round M1: harness/ file count (a flood of empty files is bloat too)
    "fixed_margin": (float, 0.001, 0.5, 0.02),
}
SPLIT_BOUNDS = {"train": (1, 5000), "dev": (2, 5000), "holdout": (2, 5000)}  # dev/holdout >= 2: a spread needs two
NAME_RX = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
NOUN_RX = re.compile(r"[a-z]{2,16}")
METRIC_RX = re.compile(r"[a-z][a-z0-9_]{0,39}")
COMMIT_RX = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
SHA256_RX = re.compile(r"[0-9a-f]{64}")
MAX_GOAL = 120
GOAL_BAD = re.compile(r"[\x00-\x1f\x7f<>{}`\\\u0085\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")  # R8: bidi, zero-width


@dataclass(frozen=True)
class LoopSpec:
    name: str
    goal: str
    item_noun: str
    item_noun_plural: str
    primary: str
    direction: str
    baseline: str  # a commit id, or BASELINE_INITIAL
    splits: Mapping[str, int]
    rung: str
    budgets: Mapping[str, float]
    proposer_model: str
    eval_model: str
    best_of: int
    runs_candidate_code: bool
    sha256: str  # of the raw loop.json bytes
    headroom: tuple[float, float] = HEADROOM_DEFAULT  # RG: (low, high), both in 0-1, low < high
    shadow: tuple[int, int] | None = None  # 5.2 D3: (fresh items per batch, batches); None: no fresh items
    ceiling_checks: tuple[str, ...] = ()  # 5.2 D4: the free no-AI checks' names, in loop.json's order (none: ())
    slices: tuple[str, ...] | None = None  # 5.2 D5: the declared slices, in loop.json's order (None: not declared)
    slice_margin: float = SLICE_MARGIN_DEFAULT  # 5.2 D5: the slice guard's set amount
    cost_share: float = COST_SHARE_DEFAULT  # 5.2 D5: the cost and quality rule's share
    look_limits: tuple[int, int] | None = None  # 5.2 D6: (warn, fresh_set) looks; None: sized to the unseen set
    shadow_margin: float | None = None  # 5.2 D3q: the shadow block's own margin; None: loop_gates.SHADOW_MARGIN
    default_repeats: int = 1  # 5.2 DR: the repeats a launch starts at when the request names none


def _strict_json(raw: bytes):
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(items)

    def constant(_name):
        raise ValueError("not a JSON number")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _is_int(value, lo, hi) -> bool:
    return type(value) is int and lo <= value <= hi


def _is_num(value, lo, hi) -> bool:
    try:  # RG review 2 L4: math.isfinite(10 ** 400) raises OverflowError; such a number is simply out of range
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and lo <= value <= hi
    except OverflowError:
        return False


def plural_of(noun: str) -> str:
    if noun.endswith(("s", "x", "z", "ch", "sh")):
        return noun + "es"
    if noun.endswith("y") and noun[-2:-1] not in "aeiou":
        return noun[:-1] + "ies"
    return noun + "s"


def parse_loop_spec(raw: bytes) -> LoopSpec:
    if not isinstance(raw, bytes) or len(raw) > MAX_SPEC_BYTES:
        raise LoopError("loop.json is too large.")
    try:
        doc = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise LoopError("loop.json is not valid JSON.") from None
    if not isinstance(doc, dict):
        raise LoopError("loop.json is not an object.")
    if set(doc) - SPEC_KEYS:
        raise LoopError("loop.json has a key the loop format does not know.")
    if (SPEC_KEYS - SPEC_OPTIONAL) - set(doc):
        raise LoopError("loop.json lacks a required key.")
    if not isinstance(doc["name"], str) or not NAME_RX.fullmatch(doc["name"]):
        raise LoopError("The loop's name is not a short lowercase name.")
    goal = doc["goal"]
    if not isinstance(goal, str) or not goal or len(goal) > MAX_GOAL or goal != goal.strip() or GOAL_BAD.search(goal):
        raise LoopError(f"The loop's goal is not one line of plain text of at most {MAX_GOAL} characters.")
    noun = doc["item_noun"]
    if not isinstance(noun, str) or not NOUN_RX.fullmatch(noun):
        raise LoopError("The loop's item noun is not a short lowercase word.")
    noun_plural = doc.get("item_noun_plural", plural_of(noun))
    if not isinstance(noun_plural, str) or not re.fullmatch(r"[a-z]{2,18}", noun_plural):
        raise LoopError("The loop's plural item noun is not a short lowercase word.")
    if not isinstance(doc["primary"], str) or not METRIC_RX.fullmatch(doc["primary"]):
        raise LoopError("The loop's primary metric is not a metric name.")
    if doc["direction"] not in DIRECTIONS:
        raise LoopError("The loop's direction is not max or min.")
    baseline = doc["baseline"]
    if not isinstance(baseline, str) or not (baseline == BASELINE_INITIAL or COMMIT_RX.fullmatch(baseline)):
        raise LoopError('The loop\'s baseline is not a commit id or "initial".')
    splits = doc["splits"]
    if not isinstance(splits, dict) or set(splits) != set(SPLITS) \
            or any(not _is_int(splits[s], *SPLIT_BOUNDS[s]) for s in SPLITS):
        raise LoopError("The loop's split counts are not train, dev and holdout item counts in range.")
    if doc["rung"] not in RUNGS:
        raise LoopError("The loop's rung is not 5A or 5B.")
    budgets = doc["budgets"]
    if not isinstance(budgets, dict) or set(budgets) - set(BUDGETS):
        raise LoopError("The loop's budgets are not an object of known budgets.")
    resolved: dict[str, float] = {}
    for key, (kind, lo, hi, default) in BUDGETS.items():
        value = budgets.get(key, default)
        ok = _is_int(value, lo, hi) if kind is int else _is_num(value, lo, hi)
        if not ok:
            raise LoopError(f"The loop's budget {key} is not a number from {lo:g} to {hi:g}.")
        resolved[key] = value if kind is int else float(value)
    if resolved["max_total_lines"] < resolved["max_file_lines"]:
        raise LoopError("The loop's total line budget is smaller than its per-file budget.")
    models = doc["models"]
    if not isinstance(models, dict) or set(models) != {"proposer", "eval"} \
            or any(not isinstance(m, str) or m not in LOOP_MODELS for m in models.values()):
        raise LoopError("The loop's models are not a proposer and an eval model from the allowed list.")
    best_of = doc.get("best_of", 1)
    if not _is_int(best_of, 1, 3):
        raise LoopError("The loop's best_of is not 1, 2 or 3.")
    if type(doc["runs_candidate_code"]) is not bool:
        raise LoopError("The loop's runs_candidate_code is not true or false.")
    band = doc.get("headroom", list(HEADROOM_DEFAULT))
    if not isinstance(band, list) or len(band) != 2 or not all(_is_num(v, 0, 1) for v in band) or not band[0] < band[1]:
        raise LoopError("The loop's headroom is not two numbers from 0 to 1, the lower one first.")
    shadow = doc.get("shadow")
    if shadow is not None and (not isinstance(shadow, dict) or set(shadow) - {"margin"} != set(SHADOW_BOUNDS)
                               or not all(_is_int(shadow[k], *SHADOW_BOUNDS[k]) for k in SHADOW_BOUNDS)
                               or ("margin" in shadow and not _is_num(shadow["margin"], *SHADOW_MARGIN_BOUNDS))):
        raise LoopError(f"The loop's shadow is not {{items, batches}} or {{items, batches, margin}}: fresh items per "
                        f"batch, the batch count and an optional margin from {SHADOW_MARGIN_BOUNDS[0]:g} to "
                        f"{SHADOW_MARGIN_BOUNDS[1]:g}.")
    ceilings = doc.get("ceiling_checks", [])
    if not isinstance(ceilings, list) or ("ceiling_checks" in doc and not 1 <= len(ceilings) <= CEILING_MAX) \
            or not all(isinstance(n, str) and METRIC_RX.fullmatch(n) for n in ceilings) \
            or len(set(ceilings)) != len(ceilings):
        raise LoopError(f"The loop's ceiling_checks are not 1 to {CEILING_MAX} different short snake_case names.")
    slices = doc.get("slices")
    if slices is not None and (not isinstance(slices, list) or not 1 <= len(slices) <= SLICES_MAX
                               or not all(isinstance(n, str) and METRIC_RX.fullmatch(n) for n in slices)
                               or len(set(slices)) != len(slices)):
        raise LoopError(f"The loop's slices are not 1 to {SLICES_MAX} different short snake_case names.")
    slice_margin = doc.get("slice_margin", SLICE_MARGIN_DEFAULT)
    if not _is_num(slice_margin, *SLICE_MARGIN_BOUNDS):
        raise LoopError(f"The loop's slice_margin is not a number from {SLICE_MARGIN_BOUNDS[0]:g} to "
                        f"{SLICE_MARGIN_BOUNDS[1]:g}.")
    cost_share = doc.get("cost_share", COST_SHARE_DEFAULT)
    if not _is_num(cost_share, *COST_SHARE_BOUNDS):
        raise LoopError(f"The loop's cost_share is not a number from {COST_SHARE_BOUNDS[0]:g} to "
                        f"{COST_SHARE_BOUNDS[1]:g}.")
    limits = doc.get("look_limits")
    if "look_limits" in doc and (not isinstance(limits, dict) or set(limits) != {"warn", "fresh_set"}
                               or not _is_int(limits["warn"], 1, LOOK_LIMIT_MAX - 1)
                               or not _is_int(limits["fresh_set"], 2, LOOK_LIMIT_MAX)
                               or not limits["warn"] < limits["fresh_set"]):
        raise LoopError(f"The loop's look_limits are not {{warn, fresh_set}}: whole numbers, warn below fresh_set, at "
                        f"most {LOOK_LIMIT_MAX}.")
    default_repeats = doc.get("default_repeats", 1)
    if not _is_int(default_repeats, 1, REPEATS_LIMIT):
        raise LoopError(f"The loop's default_repeats is not a whole number from 1 to {REPEATS_LIMIT}.")
    return LoopSpec(doc["name"], goal, noun, noun_plural, doc["primary"], doc["direction"], baseline,
                    {s: splits[s] for s in SPLITS}, doc["rung"], resolved, models["proposer"], models["eval"], best_of,
                    doc["runs_candidate_code"], hashlib.sha256(raw).hexdigest(), (float(band[0]), float(band[1])),
                    None if shadow is None else (shadow["items"], shadow["batches"]), tuple(ceilings),
                    None if slices is None else tuple(slices), float(slice_margin), float(cost_share),
                    None if limits is None else (limits["warn"], limits["fresh_set"]),
                    None if shadow is None or "margin" not in shadow else float(shadow["margin"]), default_repeats)


def shadow_manifest_days(raw: bytes | None) -> int | None:
    """5.2 D3q (M1): the fresh day count a pinned `immutable/shadow/manifest.json` declares, or None when it is missing
    or not exactly {"format": 1, "days": <whole number from 0>} (a bad manifest offers no shadow; nothing is spent)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > SHADOW_MANIFEST_MAX:
        return None
    try:
        doc = json.loads(bytes(raw).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(doc, dict) or set(doc) != {"format", "days"} or doc["format"] != 1 \
            or type(doc["format"]) is not int or not _is_int(doc["days"], 0, 10 ** 7):
        return None
    return doc["days"]


SPLIT_WORDS = {"train": "practice", "dev": "check", "holdout": "unseen"}


def split_label(spec: LoopSpec, split: str) -> str:
    """The split in plain words with the loop's noun: "practice days", "check tasks", "unseen days"."""
    return f"{SPLIT_WORDS[split]} {spec.item_noun_plural}"


# --- paths ----------------------------------------------------------------------------------------------------------------
WINDOWS_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))})
SAFE_SEGMENT_RX = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.+ -]{0,99}")


def safe_rel_path(path: str) -> bool:
    """A clean relative POSIX path that is safe to create on Windows: no `..`, `.`, `.git`, empty, absolute, drive,
    backslash, colon or control-character part, no reserved device name, no part ending in a dot or space."""
    if not isinstance(path, str) or not path or len(path) > 400 or path.startswith("/"):
        return False
    parts = path.split("/")
    if len(parts) > 20:
        return False
    for part in parts:
        if not SAFE_SEGMENT_RX.fullmatch(part) or part.endswith((".", " ")) or part.lower() == ".git":
            return False
        if part.split(".", 1)[0].lower() in WINDOWS_RESERVED:
            return False
    return True


# --- the tree hash and the commit <-> hash record -------------------------------------------------------------------------
def tree_hash_entries(entries: Iterable[tuple[str, bytes]]) -> str:
    """sha256 over the sorted (by UTF-8 bytes) relative POSIX paths and contents: path, NUL, sha256 hex, NUL per file."""
    items = list(entries)
    paths = [p for p, _ in items]
    if len(paths) != len(set(paths)):
        raise LoopError("A path occurs twice in the tree.")
    if any(not safe_rel_path(p) for p in paths):
        raise LoopError("A path in the tree is not a clean relative path.")
    h = hashlib.sha256()
    for path, data in sorted(items, key=lambda item: item[0].encode("utf-8")):
        h.update(path.encode("utf-8") + b"\0" + hashlib.sha256(data).hexdigest().encode("ascii") + b"\0")
    return h.hexdigest()


def _regular_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False  # a symlink, a junction or any other reparse point
    return stat.S_ISREG(st.st_mode)


def read_tree(root: Path, include: Sequence[str] | None = None, *, max_files: int = 5000,
              max_bytes: int = 64 * 1024 * 1024) -> list[tuple[str, bytes]]:
    """Every file under `root` (or only under the top-level names in `include`) as (relative POSIX path, bytes). Refuses a
    symlink, junction or other non-regular entry anywhere, and an unsafe name. Directories themselves are not hashed (git
    does not track them either)."""
    root = Path(root)
    if not root.is_dir() or not _is_plain_dir(root):
        raise LoopError("The folder to hash is missing or not a plain folder.")
    out: list[tuple[str, bytes]] = []
    total = 0
    if include is None:
        stack = list(root.iterdir())
    else:
        stack = [root / name for name in include if os.path.lexists(root / name)]
    while stack:
        here = stack.pop()
        if _is_plain_dir(here):
            stack.extend(here.iterdir())
            continue
        if not _regular_file(here):
            raise LoopError("The tree holds a link or a special file.")
        rel = here.relative_to(root).as_posix()
        if not safe_rel_path(rel):
            raise LoopError("The tree holds a file with an unsafe name.")
        data = here.read_bytes()
        total += len(data)
        out.append((rel, data))
        if len(out) > max_files or total > max_bytes:
            raise LoopError("The tree is too large to hash.")
    return out


def _is_plain_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False
    return stat.S_ISDIR(st.st_mode)


def tree_hash_dir(root: Path, include: Sequence[str] | None = None) -> str:
    return tree_hash_entries(read_tree(root, include))


def harness_tree_hash(harness_dir: Path) -> str:
    """The harness version's identity: the tree hash of `harness/` (paths relative to harness/)."""
    return tree_hash_dir(harness_dir)


@dataclass(frozen=True)
class HarnessVersion:
    """The runner's mapping between a git commit (sha1, or sha256 in a sha256 repo) and its harness tree hash (sha256)."""
    commit: str
    tree_hash: str

    def __post_init__(self):
        if not isinstance(self.commit, str) or not COMMIT_RX.fullmatch(self.commit):
            raise LoopError("The version's commit is not a commit id.")
        if not isinstance(self.tree_hash, str) or not SHA256_RX.fullmatch(self.tree_hash):
            raise LoopError("The version's tree hash is not a sha256.")

    def record(self) -> dict:
        return {"commit": self.commit, "tree_hash": self.tree_hash}

    @classmethod
    def from_record(cls, doc) -> "HarnessVersion":
        if not isinstance(doc, dict) or set(doc) != {"commit", "tree_hash"}:
            raise LoopError("The version record is not a commit and a tree hash.")
        return cls(doc["commit"], doc["tree_hash"])


# --- git helpers (injected runner) ------------------------------------------------------------------------------------------
GitCall = Callable[..., object]
REGULAR_MODES = frozenset({"100644", "100755"})
GRADER_PATHS = ("immutable", "loop.json")
NO_CONVERT = ["-c", "core.autocrlf=false", "-c", "core.eol=lf", "-c", "core.safecrlf=false"]
MAX_EXPORT_MEMBER = 32 * 1024 * 1024
MAX_EXPORT_TOTAL = 64 * 1024 * 1024  # (SG fix round L3: the cat-file --batch answer is read into memory at once)
MAX_EXPORT_FILES = 5000


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    oid: str
    size: int
    path: str


def _check_commit(commit: str) -> None:
    if not isinstance(commit, str) or not COMMIT_RX.fullmatch(commit):
        raise ExportError("That is not a commit id.")


# Review R6: replace refs (`git replace`) could make ls-tree and the export agree on substituted objects; pathspecs are
# literal (no glob magic). Every git call of this module runs with both.
GIT_GLOBAL = ["--no-replace-objects", "--literal-pathspecs"]


# Fix round M1: launcher.GitRunner keeps only the first 128 KB of git's output, silently, so a long diff or tree listing
# came back cut off (a 1,400-file diff passed the rung gates). This module's own runner reads MAX_GIT_OUT + 1 bytes and
# says whether the answer is complete; `_git_ok` refuses any answer not marked complete, so a runner that can't say
# (launcher.GitRunner) fails closed. 16 MiB holds a listing of MAX_EXPORT_FILES paths of the longest allowed length.
MAX_GIT_OUT = 16 * 1024 * 1024


@dataclass(frozen=True)
class LoopGitResult:
    code: int
    out: bytes = b""
    complete: bool = True  # False: git wrote more than the runner's limit (the answer is cut off)
    refusal: str | None = None  # SG: the plain sentence when the loop repo's own git settings run programs (code 125)


class LoopGitRunner:
    """git with an argument list (no shell), no window, a timeout (the launcher's GIT_TIMEOUT_S, read at call time),
    stdout to a temp file, the tree killed by pid on a timeout; and the whole output up to `max_out` (this runner's, or
    the call's), with `complete` False past it. stdin is closed, or a request list from a temp file (cat-file --batch).
    SG: safe_git's environment and overrides (as launcher.GitRunner: no system or global config, no fsmonitor, hooks,
    filters, signing...), and a loop repo whose own config runs programs is refused with LoopGitResult(125, refusal=...):
    an earlier agent could have written that config."""

    def __init__(self, exe: str | None = None, max_out: int = MAX_GIT_OUT):
        self.exe = exe or shutil.which("git")
        self.max_out = max_out

    def __call__(self, cwd: Path, args: list[str], *, timeout: float | None = None, stdin: bytes | None = None,
                 max_out: int | None = None) -> LoopGitResult:
        import subprocess

        from core import safe_git
        from core.agents import launcher  # (late: the launcher is large, and only the timeout and kill are shared)
        timeout = launcher.GIT_TIMEOUT_S if timeout is None else timeout
        limit = self.max_out if max_out is None else max_out
        if self.exe is None:
            return LoopGitResult(127)
        env = safe_git.agent_env()
        check = safe_git.agent_check(self.exe, cwd, env, timeout)
        if check.code != 0:
            return LoopGitResult(check.code, refusal=check.sentence)
        try:
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as given, tempfile.TemporaryFile() as err:
                if stdin is not None:  # (from a file, never a pipe: the launcher's reason, b9b S7)
                    given.write(stdin)
                    given.seek(0)
                proc = subprocess.Popen([self.exe, *args], cwd=str(cwd), stdout=out, stderr=err,
                                        stdin=subprocess.DEVNULL if stdin is None else given, env=env,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                try:
                    code = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    launcher._kill_tree(proc)
                    return LoopGitResult(126)
                out.seek(0)
                data = out.read(limit + 1)
                refusal = None
                if code != 0:  # (SG fix round: stderr read only for the dubious-ownership sentence, then dropped)
                    err.seek(0)
                    refusal = safe_git.agent_failure(err.read(safe_git.MAX_STDERR_BYTES))
                return LoopGitResult(code, data[:limit], len(data) <= limit, refusal)
        except OSError:
            return LoopGitResult(126)


def _git_ok(git: GitCall, repo: Path, args: list[str], what: str, **kw) -> bytes:
    done = git(Path(repo), [*GIT_GLOBAL, *args], **kw)
    refusal = getattr(done, "refusal", None)
    if isinstance(refusal, str) and refusal:  # SG: the repo's own settings run programs (the runner's sentence)
        raise ExportError(refusal)
    if getattr(done, "code", 1) != 0:
        raise ExportError(f"git could not {what}.")
    if getattr(done, "complete", False) is not True:
        raise ExportError(f"git's answer was too long to read in full (while trying to {what}).")
    return getattr(done, "out", b"") or b""


def resolve_commit(git: GitCall, repo: Path, commit: str) -> str:
    _check_commit(commit)
    out = _git_ok(git, repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit}^{{commit}}"],
                  "find that commit").decode("ascii", "replace").strip()
    if out != commit:
        raise ExportError("That commit is not in the loop repo.")
    return out


def ls_tree(git: GitCall, repo: Path, commit: str, paths: Sequence[str]) -> list[TreeEntry]:
    """`git ls-tree -r -l -z --full-tree <commit> -- <paths>` parsed (mode type oid size TAB path)."""
    _check_commit(commit)
    raw = _git_ok(git, repo, ["ls-tree", "-r", "-l", "-z", "--full-tree", commit, "--", *paths], "list the commit's tree")
    out = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        head, sep, path = record.partition(b"\t")
        fields = head.split()
        if not sep or len(fields) != 4:
            raise ExportError("git listed the tree in an unexpected shape.")
        mode, kind, oid, size = (f.decode("ascii", "replace") for f in fields)
        try:
            text = path.decode("utf-8")
        except UnicodeDecodeError:
            raise ExportError("The grader holds a file whose name is not UTF-8.") from None
        out.append(TreeEntry(mode, kind, oid, int(size) if size.isdigit() else -1, text))
    return out


def blob_id(data: bytes, oid_len: int = 40) -> str:
    """The git object id of a blob with these bytes (sha1, or sha256 in a sha256 repository)."""
    algo = hashlib.sha1 if oid_len == 40 else hashlib.sha256
    return algo(b"blob %d\0" % len(data) + data).hexdigest()


def _checked_entries(git: GitCall, repo: Path, entries: Sequence[TreeEntry], what: str) -> list[TreeEntry]:
    """The refusals shared by the grader and the harness export: only regular files, safe paths, no `export-`
    attribute in any listed .gitattributes, no two paths that differ only in case. The root .gitattributes is read but
    left out (it applies to the export but is not part of it). (SG: the cat-file export applies no attribute, so the
    `export-` refusal now only keeps the old rule: a repo that relies on export-ignore is told, never silently changed.)"""
    out: list[TreeEntry] = []
    for entry in entries:
        if entry.mode not in REGULAR_MODES or entry.kind != "blob":
            raise ExportError(f"The {what} holds something that is not a regular file (a link or a submodule).")
        if not safe_rel_path(entry.path):
            raise ExportError(f"The {what} holds a file with an unsafe path.")
        if entry.path.rsplit("/", 1)[-1] == ".gitattributes":
            text = _git_ok(git, repo, ["cat-file", "blob", entry.oid], "read a .gitattributes file")
            if b"export-" in text.lower():
                raise ExportError("A committed .gitattributes changes what the export holds (export- attribute).")
        if entry.path == ".gitattributes":
            continue
        out.append(entry)
    folded = [e.path.casefold() for e in out]
    if len(folded) != len(set(folded)):
        raise ExportError(f"Two {what} files differ only in upper and lower case.")
    return out


def list_grader_tree(git: GitCall, repo: Path, commit: str) -> list[TreeEntry]:
    """The pinned commit's grader files (`immutable/` and `loop.json`), with the C0 (c) refusals: anything that is not a
    regular file (a symlink 120000 or a submodule 160000), an unsafe path, two paths that differ only in case, a
    `.gitattributes` (at the root or inside immutable/) with an `export-` attribute, and a committed `data/private/`."""
    grader = _checked_entries(git, repo, ls_tree(git, repo, commit, [*GRADER_PATHS, ".gitattributes"]), "grader")
    names = {e.path for e in grader}
    if "loop.json" not in names or "immutable/eval.py" not in names:
        raise ExportError("The commit has no loop.json or no immutable/eval.py.")
    if len(grader) > MAX_EXPORT_FILES or sum(e.size for e in grader) > MAX_EXPORT_TOTAL \
            or any(not 0 <= e.size <= MAX_EXPORT_MEMBER for e in grader):
        raise ExportError("The grader is too large to export.")
    if _git_ok(git, repo, ["ls-tree", "--full-tree", commit, "--", "data/private"], "list the commit's tree").strip():
        raise ExportError("The commit holds data/private/, which must never be committed.")
    return grader


@dataclass
class GraderExport:
    """A fresh, read-only export of the grader. `root` holds `immutable/` and `loop.json`. Delete it with `remove()` or
    by leaving the `with` block (the plan's "deletes the folder afterwards")."""
    root: Path
    folder: Path
    tree_hash: str
    files: tuple[TreeEntry, ...] = field(default_factory=tuple)

    def remove(self) -> None:
        remove_tree(self.folder)

    def __enter__(self) -> "GraderExport":
        return self

    def __exit__(self, *exc) -> None:
        self.remove()


def remove_tree(path: Path) -> None:
    """Delete a folder that may hold read-only files (the export). Never follows a link out of it."""
    def writable_then_retry(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except FileNotFoundError:
            pass
    if Path(path).exists():
        shutil.rmtree(path, onexc=writable_then_retry)


def _write_export(git: GitCall, repo: Path, folder: Path, entries: Sequence[TreeEntry], what: str) -> Path:
    """SG (C1a review M1): every listed blob written into `folder`/x from ONE `git cat-file --batch`, with jobs.py's
    shared writer (raw object bytes: git runs no attribute, filter, smudge or eol conversion there, whatever the repo's
    .gitattributes, $GIT_DIR/info/attributes or core.attributesFile say; `git archive` ran them before any check could
    refuse). Each blob is checked against its listed id and size, written as a NEW regular file at its listed safe path,
    then made read-only; anything more or less in git's answer is refused. Returns the export root."""
    from . import jobs  # (late: jobs imports stage_checks, which this module otherwise never needs)
    request = "".join(f"{e.oid}\n" for e in entries).encode("ascii")
    out = _git_ok(git, repo, ["-c", f"core.attributesFile={os.devnull}", *NO_CONVERT, "cat-file", "--batch"],
                  f"export the {what}", stdin=request, max_out=sum(e.size for e in entries) + 160 * len(entries))
    root = folder / "x"
    try:
        root.mkdir()
        jobs._write_blobs(out, root, [jobs.Entry(e.mode, e.oid, e.size, e.path) for e in entries])
    except jobs.JobError as refused:
        raise ExportError(refused.message) from None
    except OSError:  # fix round L3: a disk error is a refused export, never a crash
        raise ExportError("The export could not be written.") from None
    return root


def list_harness_tree(git: GitCall, repo: Path, commit: str) -> list[TreeEntry]:
    """The commit's `harness/` files with the grader's refusals (regular files only, safe paths, no case collision, no
    `export-` attribute in the root or any harness .gitattributes). Review R2/R7: a link or submodule under harness/ is
    refused here, so the runner turns it into a reject."""
    out = _checked_entries(git, repo, ls_tree(git, repo, commit, ["harness", ".gitattributes"]), "harness")
    if not out:
        raise ExportError("The commit has no harness/ files.")
    if len(out) > MAX_EXPORT_FILES or sum(e.size for e in out) > MAX_EXPORT_TOTAL \
            or any(not 0 <= e.size <= MAX_EXPORT_MEMBER for e in out):  # SG: the total too (cat-file reads it at once)
        raise ExportError("The harness is too large to export.")
    return out


@dataclass
class HarnessExport:
    """The candidate's committed `harness/`, exported like the grader (review R2: the version that is hashed, budgeted
    and scored is exactly the commit that would be promoted, never extra untracked or ignored files in a worktree).
    `harness` is the folder to pass to eval.py --harness."""
    harness: Path
    folder: Path
    tree_hash: str

    def remove(self) -> None:
        remove_tree(self.folder)

    def __enter__(self) -> "HarnessExport":
        return self

    def __exit__(self, *exc) -> None:
        self.remove()


def export_harness(git: GitCall, repo: Path, commit: str, work_parent: Path) -> HarnessExport:
    """The commit's harness/ into a fresh folder under `work_parent` (read-only), with its harness tree hash."""
    _check_commit(commit)
    resolve_commit(git, repo, commit)
    entries = list_harness_tree(git, repo, commit)
    Path(work_parent).mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="harness-", dir=work_parent))
    try:
        root = _write_export(git, repo, folder, entries, "harness")
        digest = harness_tree_hash(root / "harness")
        return HarnessExport(root / "harness", folder, digest)
    except BaseException:
        remove_tree(folder)
        raise


def export_grader(git: GitCall, repo: Path, commit: str, work_parent: Path, *,
                  expect_hash: str | None = None) -> GraderExport:
    """`immutable/` + `loop.json` at `commit`, each blob from `git cat-file --batch` (SG: `_write_export`), into a fresh
    private folder under `work_parent`, with every refusal of `list_grader_tree` and of the blob check; files read-only
    (SG: no filter or attribute of the repo runs); the tree hash computed, and compared with
    `expect_hash` when given ("Grader files changed" on a mismatch). The folder is deleted on every failure; on success
    the caller deletes it (a `with` block)."""
    _check_commit(commit)
    if expect_hash is not None and (not isinstance(expect_hash, str) or not SHA256_RX.fullmatch(expect_hash)):
        raise ExportError("The stored grader hash is not a sha256.")
    resolve_commit(git, repo, commit)
    entries = list_grader_tree(git, repo, commit)
    Path(work_parent).mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="grader-", dir=work_parent))
    try:
        root = _write_export(git, repo, folder, entries, "grader")
        digest = tree_hash_dir(root)
        if expect_hash is not None and digest != expect_hash:
            raise ExportError("Grader files changed.")
        return GraderExport(root, folder, digest, tuple(entries))
    except BaseException:
        remove_tree(folder)
        raise


def grader_hash_at(git: GitCall, repo: Path, commit: str, work_parent: Path) -> str:
    """The grader tree hash of a commit (the pin at setup, or a candidate for the tamper gate); the export is deleted."""
    with export_grader(git, repo, commit, work_parent) as export:
        return export.tree_hash


@dataclass(frozen=True)
class PinSummary:
    commit: str
    tree_hash: str
    author_date: str
    files: tuple[tuple[str, int], ...]  # (path, size) of every grader file
    changed_since: tuple[str, ...] | None  # grader files changed since the last approved pin (None: the first pin)


def pin_summary(git: GitCall, repo: Path, commit: str, work_parent: Path, previous: str | None = None) -> PinSummary:
    """What the Hello summary shows for a pin (plan §5.1, review M9): the commit, its grader hash, every grader file with
    its size and the commit's author date, and the grader files changed since the last approved pin."""
    with export_grader(git, repo, commit, work_parent) as export:
        digest, files = export.tree_hash, tuple((e.path, e.size) for e in export.files)
    date = _git_ok(git, repo, ["show", "-s", "--no-show-signature", "--format=%aI", commit, "--"],
                   "read the commit's date").decode("ascii", "replace").strip()
    changed = None
    if previous is not None:
        resolve_commit(git, repo, previous)
        changed = tuple(p for _status, p in diff_name_status(git, repo, previous, commit, list(GRADER_PATHS)))
    return PinSummary(commit, digest, date, files, changed)


def _diff(git: GitCall, repo: Path, parent: str, candidate: str, fmt: str, paths: Sequence[str]) -> bytes:
    _check_commit(parent)
    _check_commit(candidate)
    return _git_ok(git, repo, ["diff", fmt, "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
                               parent, candidate, "--", *paths], "compare the two versions")


def diff_name_status(git: GitCall, repo: Path, parent: str, candidate: str,
                     paths: Sequence[str] = ()) -> list[tuple[str, str]]:
    """(status letter, path) of every file that differs between the two commits; renames are a delete and an add."""
    fields = [f for f in _diff(git, repo, parent, candidate, "--name-status", paths).split(b"\0")]
    out = []
    i = 0
    while i + 1 < len(fields) and fields[i]:
        out.append((fields[i].decode("ascii", "replace")[:1], fields[i + 1].decode("utf-8", "replace")))
        i += 2
    return out


def diff_new_modes(git: GitCall, repo: Path, parent: str, candidate: str, paths: Sequence[str] = ()) -> list[str]:
    """The new file mode of every changed file (`git diff --raw`): 100644/100755 regular, 120000 link, 160000 submodule,
    000000 deleted."""
    fields = _diff(git, repo, parent, candidate, "--raw", paths).split(b"\0")
    out = []
    for header in fields[0:-1:2]:  # header, path, header, path, ... (--no-renames: one path each)
        parts = header[1:].split() if header.startswith(b":") else []
        out.append(parts[1].decode("ascii", "replace") if len(parts) >= 2 else "?")
    return out


def diff_numstat(git: GitCall, repo: Path, parent: str, candidate: str,
                 paths: Sequence[str] = ()) -> list[tuple[int | None, int | None, str]]:
    """(added, deleted, path) per file; None for a binary file's counts."""
    out = []
    for record in _diff(git, repo, parent, candidate, "--numstat", paths).split(b"\0"):
        if not record:
            continue
        parts = record.split(b"\t", 2)
        if len(parts) != 3:
            continue
        added, deleted = (int(p) if p.isdigit() else None for p in parts[:2])
        out.append((added, deleted, parts[2].decode("utf-8", "replace")))
    return out


# --- the eval file (plan §5) ------------------------------------------------------------------------------------------------
MAX_EVAL_BYTES = 4 * 1024 * 1024
MAX_EVAL_ITEMS = 5000
MAX_NAMES = 64
MAX_RUNS = 5
MAX_ABS = 1e9
EVAL_KEYS = frozenset({"format", "split", "runs", "cost_usd", "model_calls", "artifact", "dataset"})
EVAL_OPTIONAL = frozenset({"artifact", "dataset"})
# 5.2 D6 (plan §9): the grader contract for a loop whose data is re-exported (the calendar's rolling split, D6x). The eval
# file may carry `dataset`: {"version": V, and optionally "reason", "moved_from_unseen", "new_items", "to_shadow"}.
# - `version` (DATASET_VERSION_RX): the data's export version. A new one starts a new chart segment, and the looks are
#   counted per version from then on. The collector keeps only a hash of it (never the string) and shows a segment number.
# - `reason` (DATASET_REASONS): why it changed. Not sent: moved_from_unseen > 0 reads split_moved, new_items > 0
#   items_added, otherwise unknown.
# - `moved_from_unseen` (n): how many of the new check items were unseen items before. The collector then carries their
#   looks with them: `looks_carried` is its own count of the looks the old unseen set had (each moved item had that
#   many). Not sent: both read "not reported", never a guess. A grader may also send `looks_carried` (a count, checked
#   like the others): it is accepted and ignored, the collector's own count is the one recorded (D6 review 3).
# - `new_items`: how many items the export added; `to_shadow`: how many of them went to a waiting shadow's batches
#   (counts only; the moving is the split script's). Not sent: "not reported".
# Never a day name, a date or an item id: counts and the version label only (and the version is hashed on arrival).
DATASET_KEYS = frozenset({"version", "reason", "moved_from_unseen", "new_items", "to_shadow", "looks_carried"})
DATASET_COUNTS = ("moved_from_unseen", "new_items", "to_shadow")
DATASET_REASONS = ("re_export", "split_moved", "items_added", "unknown")
DATASET_VERSION_RX = re.compile(r"[A-Za-z0-9_.-]{1,40}")
MAX_DATASET_COUNT = 1_000_000
RUN_KEYS = frozenset({"metrics", "items", "checks", "slices"})
RUN_OPTIONAL = frozenset({"slice_items"})  # 5.2 D5: each slice's item count (optional: "too small to judge" needs it)
ARTIFACT_RX = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}(?:/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}){0,4}")


@dataclass(frozen=True)
class ItemResult:
    score: float
    passed: bool


@dataclass(frozen=True)
class EvalRun:
    metrics: Mapping[str, float]
    items: Mapping[str, ItemResult]  # keyed by the item's sha256 (the collector salts them before any event)
    checks: Mapping[str, bool]
    slices: Mapping[str, float]
    slice_items: Mapping[str, int] | None = None  # 5.2 D5: each slice's item count, when the grader gives it


@dataclass(frozen=True)
class DatasetReport:
    """5.2 D6: what an eval file says about its data's export (the grader contract above). None: not reported."""
    version: str
    reason: str | None = None
    moved_from_unseen: int | None = None
    new_items: int | None = None
    to_shadow: int | None = None


@dataclass(frozen=True)
class EvalFile:
    split: str
    runs: tuple[EvalRun, ...]
    cost_usd: float
    model_calls: int
    artifact: str | None  # a relative path next to the eval file (train failures only)
    undeclared: int = 0  # 5.2 D5: how many slice names the file reported that the loop does not declare (dropped)
    dataset: DatasetReport | None = None  # 5.2 D6: the data's export version and counts (None: the file has none)

    def values(self, metric: str) -> list[float]:
        """The metric's value in each run (the K dev re-runs give the noise floor's σ_run)."""
        return [run.metrics[metric] for run in self.runs]

    def item_means(self) -> list[float]:
        """Each run's mean item score: the noise floor's σ_run input (on the scale of its paired differences)."""
        return [statistics.fmean(item.score for item in run.items.values()) for run in self.runs]

    def item_scores(self, run: int = 0) -> dict[str, float]:
        return {key: item.score for key, item in self.runs[run].items.items()}

    def item_averages(self) -> dict[str, float]:
        """RG: each item's score averaged over the file's runs (R repeats on the unseen items; one run: its scores)."""
        return {key: statistics.fmean(run.items[key].score for run in self.runs) for key in self.runs[0].items}

    def item_passes(self, run: int = 0) -> dict[str, bool]:
        return {key: item.passed for key, item in self.runs[run].items.items()}


def _names_numbers(value, what: str, lo: float = -MAX_ABS, hi: float = MAX_ABS) -> dict[str, float]:
    if not isinstance(value, dict) or len(value) > MAX_NAMES:
        raise LoopError(f"The eval file's {what} are not a small object.")
    out = {}
    for key, number in value.items():
        if not isinstance(key, str) or not METRIC_RX.fullmatch(key) or not _is_num(number, lo, hi):
            raise LoopError(f"The eval file's {what} are not names with numbers in range.")
        out[key] = float(number)
    return out


def read_eval_file(raw: bytes, *, split: str, primary: str, runs: int = 1, items: int | None = None,
                   declared: Sequence[str] | None = None) -> EvalFile:
    """The eval's JSON, read with an allowlist: names and numbers only, bounded. `runs` is the --repeat count; `items`
    (optional) is the split's item count from loop.json. Any other shape is refused (the runner counts it a crash).
    5.2 D5: `declared` is the loop's declared slices (None: the loop declares none, and every slice is kept as before);
    a slice (and its item count) the list does not name is dropped, and the number of such names is `undeclared`."""
    if split not in (*SPLITS, SHADOW_SPLIT) or not _is_int(runs, 1, MAX_RUNS):
        raise LoopError("The eval file was asked for with an unknown split or run count.")
    if not isinstance(raw, bytes) or len(raw) > MAX_EVAL_BYTES:
        raise LoopError("The eval file is too large.")
    try:
        doc = _strict_json(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise LoopError("The eval file is not valid JSON.") from None
    if not isinstance(doc, dict) or set(doc) - EVAL_KEYS or (EVAL_KEYS - EVAL_OPTIONAL) - set(doc):
        raise LoopError("The eval file does not have exactly the known keys.")
    if type(doc["format"]) is not int or doc["format"] != 1:
        raise LoopError("The eval file's format is not 1.")
    if doc["split"] != split:
        raise LoopError("The eval file is for another split.")
    if not _is_num(doc["cost_usd"], 0, 1000):
        raise LoopError("The eval file's cost is not a number from 0 to 1000.")
    if not _is_int(doc["model_calls"], 0, 1_000_000):
        raise LoopError("The eval file's model call count is not a whole number in range.")
    artifact = doc.get("artifact")
    if artifact is not None:
        if split != "train":
            raise LoopError("The eval file points to failure details for check or unseen items.")
        if not isinstance(artifact, str) or not ARTIFACT_RX.fullmatch(artifact) or not safe_rel_path(artifact):
            raise LoopError("The eval file's artifact is not a clean relative path.")
    dataset = read_dataset(doc["dataset"]) if "dataset" in doc else None
    raw_runs = doc["runs"]
    if not isinstance(raw_runs, list) or len(raw_runs) != runs:
        raise LoopError("The eval file does not hold one result per run.")
    parsed: list[EvalRun] = []
    item_set = None
    dropped: set[str] = set()
    for run in raw_runs:
        if not isinstance(run, dict) or not RUN_KEYS <= set(run) <= RUN_KEYS | RUN_OPTIONAL:
            raise LoopError("An eval run does not have exactly the known keys.")
        metrics = _names_numbers(run["metrics"], "metrics")
        if primary not in metrics:
            raise LoopError("An eval run has no value for the primary metric.")
        slices = _names_numbers(run["slices"], "slices")
        checks = run["checks"]
        if not isinstance(checks, dict) or len(checks) > MAX_NAMES \
                or any(not isinstance(k, str) or not METRIC_RX.fullmatch(k) or type(v) is not bool
                       for k, v in checks.items()):
            raise LoopError("The eval file's checks are not names with true or false.")
        raw_items = run["items"]
        if not isinstance(raw_items, dict) or not 1 <= len(raw_items) <= MAX_EVAL_ITEMS:
            raise LoopError("The eval file's items are not an object of 1 to 5000 items.")
        results = {}
        for key, value in raw_items.items():
            if not isinstance(key, str) or not SHA256_RX.fullmatch(key) or not isinstance(value, dict) \
                    or set(value) != {"score", "pass"} or not _is_num(value["score"], -1e6, 1e6) \
                    or type(value["pass"]) is not bool:
                raise LoopError("An eval item is not a sha256 with a score and a pass.")
            results[key] = ItemResult(float(value["score"]), value["pass"])
        if items is not None and len(results) != items:
            raise LoopError("The eval file holds another number of items than loop.json says.")
        if item_set is None:
            item_set = set(results)
        elif set(results) != item_set:
            raise LoopError("The eval runs hold different items.")
        counts = None
        if "slice_items" in run:
            counts = run["slice_items"]
            if not isinstance(counts, dict) or len(counts) > MAX_NAMES or any(
                    not isinstance(k, str) or not METRIC_RX.fullmatch(k) or not _is_int(v, 0, MAX_EVAL_ITEMS)
                    for k, v in counts.items()):
                raise LoopError("The eval file's slice item counts are not names with whole numbers in range.")
            counts = dict(counts)
        if declared is not None:  # 5.2 D5: only the loop's own slices (a grader or a writer can't add one)
            keep = set(declared)
            dropped |= (set(slices) | set(counts or {})) - keep
            slices = {k: v for k, v in slices.items() if k in keep}
            counts = None if counts is None else {k: v for k, v in counts.items() if k in keep}
        parsed.append(EvalRun(metrics, results, dict(checks), slices, counts))
    return EvalFile(split, tuple(parsed), float(doc["cost_usd"]), doc["model_calls"], artifact, len(dropped), dataset)


def read_dataset(value) -> DatasetReport:
    """5.2 D6: an eval file's `dataset` block, read with an allowlist (a bad one refuses the file, as any bad key does)."""
    if not isinstance(value, dict) or set(value) - DATASET_KEYS or "version" not in value:
        raise LoopError("The eval file's dataset is not {version, ...} with known keys.")
    version = value["version"]
    if not isinstance(version, str) or not DATASET_VERSION_RX.fullmatch(version):
        raise LoopError("The eval file's dataset version is not a short version label.")
    reason = value.get("reason")
    if reason is not None and reason not in DATASET_REASONS:
        raise LoopError("The eval file's dataset reason is not one of the known reasons.")
    counts = {k: value.get(k) for k in DATASET_COUNTS}
    sent = [*counts.values(), value.get("looks_carried")]  # D6 review 3: a reported looks_carried is checked, not kept
    if any(v is not None and not _is_int(v, 0, MAX_DATASET_COUNT) for v in sent):
        raise LoopError("The eval file's dataset counts are not whole numbers in range.")
    return DatasetReport(version, reason, **counts)


# --- the gates' file helpers (the pure gates are in loop_gates.py, D1) -----------------------------------------------
HARNESS = "harness/"
SKILLS = "harness/skills/"


def count_lines(data: bytes) -> tuple[int, int]:
    """(lines, longest line in characters). A last line without a newline counts; an empty file has 0 lines."""
    text = data.decode("utf-8", "replace")
    lines = text.splitlines()
    return len(lines), max((len(line) for line in lines), default=0)


def harness_line_counts(harness_dir: Path) -> dict[str, tuple[int, int]]:
    """path (relative to harness/) -> (lines, longest line), for the size budget. Refuses links like the tree hash."""
    return {path: count_lines(data) for path, data in read_tree(harness_dir)}


# --- the proposer's sparse checkout and permission rules (plan §5.3, §6.3 step 1) -------------------------------------------
SPARSE_PATTERNS = ("/*", "!/immutable/", "!/data/private/")  # non-cone (`git sparse-checkout set --no-cone ...`)
PROPOSER_ALLOW = ("Write(harness/**)", "Edit(harness/**)")  # C5b H1: reads come at spawn, only for the worktree
READ_TOOLS = ("Read", "Glob", "Grep")
WRITE_DENY_TOOLS = ("Write", "Edit")
PROPOSER_READ_DENY_SPECS = ("**/immutable/**", "//**/immutable/**", "//**/data/private/**", ".git", ".git/**",
                            "**/.git/**")
# No leading "/": for rules given on the command line its base is unclear. A name with no slash matches at any depth
# (gitignore), so harness/**/loop.json and harness/**/driver.md are refused too: deliberately on the safe side.
PROPOSER_WRITE_DENY_SPECS = ("immutable/**", "loop.json", "data/**", "driver.md")
RULE_PATH_BAD = re.compile(r"[()\"',*?\[\]{}!\x00-\x1f\x7f]")


def absolute_rule_specs(path: Path | str) -> tuple[str, ...]:
    """A folder as absolute permission-rule patterns covering everything under it: `//C:/x/y/**` (the launcher's matcher
    treats the drive as one segment) and `//c/x/y/**` (Claude Code's POSIX form of a Windows path)."""
    text = os.path.abspath(str(path)).replace("\\", "/").rstrip("/")
    if RULE_PATH_BAD.search(text) or not text.isascii():
        raise LoopError("A folder for the proposer's rules has a character a permission rule can't hold.")
    drive, rest = (text[:2], text[2:]) if re.match(r"[A-Za-z]:", text) else ("", text)
    specs = [f"//{drive}{rest}/**" if drive else f"/{rest}/**"]
    if drive:
        specs.append(f"//{drive[0].lower()}{rest}/**")
    for spec in specs:
        if len(spec) > 200:
            raise LoopError("A folder for the proposer's rules is too long for a permission rule.")
    return tuple(dict.fromkeys(specs))


def proposer_denies(loop_repo: Path | str, collector_dir: Path | str) -> tuple[str, ...]:
    """The proposer's deny rules (plan §5.3): Read/Glob/Grep on every immutable/ and data/private/ folder, the worktree's
    and the loop repo's .git (the holdout's objects are in the shared object store), the collector's folder and the main
    loop checkout; Write/Edit on immutable/, loop.json, data/ and driver.md."""
    specs = [*PROPOSER_READ_DENY_SPECS, *absolute_rule_specs(Path(loop_repo) / ".git"),
             *absolute_rule_specs(loop_repo), *absolute_rule_specs(collector_dir)]
    rules = [f"{tool}({spec})" for spec in dict.fromkeys(specs) for tool in READ_TOOLS]
    rules += [f"{tool}({spec})" for spec in PROPOSER_WRITE_DENY_SPECS for tool in WRITE_DENY_TOOLS]
    return tuple(rules)
