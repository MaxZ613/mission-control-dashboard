"""Stage 5.2 D1: the gate split (docs/briefs/s5-2-d1-lineage.md §1). The pure gates and the noise maths moved from
core/agents/loops.py to core/agents/loop_gates.py with no change in behaviour; these static checks pin the move: the
module's exports, the one-way import, no re-export, and the planted bugs re-pointed with nothing lost."""

import ast
import importlib.util

from core.agents import loop_gates, loops
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check_split", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

GATES_FILE, LOOPS_FILE = "core/agents/loop_gates.py", "core/agents/loops.py"
MUTANTS_BEFORE_D1 = 3681 - 3  # the whole list before the split (DX (c)), less the two c5b ref-mirror mutants 5.2 D3 and c9fix S-1 (5.2 DF-A)
# retired (a card's approval no longer moves the ref; the go-live's ref move has its own d3: mutants)
D1_PREFIX = "d1:"  # D1's own planted bugs (lineage, numbering, the loop-version id, the routes)
LATER = (D1_PREFIX, "d0b2:", "fs:", "seen-speed:", "loop-patch:", "bg:", "eta:", "wi-d: TS:", "rd:", "bw:", "tl:", "d8x:", "wf:", "d8:", "hl:", "lh:", "bc:", "mb:", "sx:", "d2:", "fn:", "fe:", "sy:", "d3:", "d4:", "d5:", "sn:", "fo:", "wn:", "wd:", "d6:", "d3q:", "lx:", "cr:", "lx2:", "cm:", "tp:", "ch:", "rp:", "lx3:", "wu:", "as:", "u3:", "u1:", "uv:", "sf3:", "sf2:", "tq:", "fx4:", "fx2:", "rtx:", "fx1:") + mc.step_prefixes(mc.STEP_MUTANTS)  # planted bugs added after the split
# (5.2 MP: and every prefix found in tools/mutants/*.py, so a new step's file touches nothing here)
# (D0b2: the grouped gates; fs/seen-speed/loop-patch: the focus-seen merge; bg, eta, wi-d: TS: the 5.2 small steps)
EXPORTS = ["GATE_ORDER", "PRE_GATES", "ITEM_CHECK_RUNGS", "MAX_LINE_CHARS", "GateResult", "gate_scope", "gate_tamper",
           "gate_repeat", "LIBRARY_FULL", "gate_budget", "gate_rung_5a", "gate_rung_5b", "gate_rung", "check_words",
           "gate_hard_checks", "NoiseFloor", "MAX_REPEATS", "scaled_run_sigma", "noise_floor", "gate_noise_floor",
           "SIGN_ALPHA", "MIN_CHANGED", "TIE_TOLERANCE", "sign_test_p", "gate_paired", "smallest_visible_gain",
           "HEADROOM_STATES", "Headroom", "headroom", "flip_counts", "flip_rate", "item_allowance", "gate_item_check",
           "OUTER_RULES_VERSION"]
# 5.2 D2's additions (typed self-improvement memory), after D1's 34
D2_EXPORTS = ["TRY_KINDS", "NOT_GIVEN", "CLAIMED_KINDS", "SHAPE_KEYS", "MAX_TARGETS", "CHECK_LABELS",
              "REPEAT_KIND_TIMES", "claimed_kind", "edit_shape", "derive_kind", "target_slices",
              "check_label", "gate_repeat_kind"]
# 5.2 D4's additions (the outer loop's fixed advice)
D4_EXPORTS = ["ADVICE", "MOVES", "NEXT_ACTIONS", "ADVICE_MOVES", "BAND_MOVES", "best_free_check", "little_room",
              "plateaued", "band_side", "advice_moves"]
# 5.2 D5's additions (richer gates, weakness groups and A/B)
D5_EXPORTS = ["noise_label", "SLICE_SIGMAS", "SLICE_MIN_ITEMS", "SLICE_STATES", "SliceCheck", "slice_sigmas",
              "slice_checks", "gate_slice_guard", "weakness", "COST_SIGMAS", "gate_cost_quality", "AB_SPLITS",
              "AB_COST_CAP_USD", "AB_REPEATS", "ab_judgement"]
# 5.2 D6's additions (unseen-set hygiene: look warnings, the dataset's segments)
D6_EXPORTS = ["LOOK_STATES", "look_limits", "look_state", "dataset_reason",
              "UNSEEN_USED_UP", "unseen_cap", "unseen_room",  # 5.2 FX1: the hard cap on unseen looks per pin
              "UNSEEN_SHORT", "unseen_words", "unseen_tries",  # (its fix round: the words and the room)
              "launch_looks",  # 5.2 BR: the launch's looks when the setup reuses the stored scores
              "used_up_words"]  # 5.2 DF-A: the agreed stop sentence with the loop's noun
# 5.2 D5: c5a's label mutant followed the label rule into loop_gates.noise_label (one rule for the card and A/B)
D5_MOVED = {"c5a: view: a small loss reads as worse, not within noise"}
# the 70 gate mutants that moved with the split (the D-X scratch list of gate mutant labels, frozen here)
MOVED_LABELS = [
    'c4: scope: harnessx/ counts as harness/',
    'c4: tamper: a changed hash passes',
    'c4: repeat: a repeat counts as a turn-down',
    'c4: budget: exactly the total budget refused',
    'c4: budget: the per-file budget not checked',
    'c4: budget: one huge line passes',
    'c4: rung 5A: an edited skill passes',
    'c4: rung 5A: a new file outside skills/ passes',
    'c4: rung 5A: an empty diff passes',
    'c4: rung 5B: a changed line counts once',
    'c4: rung 5B: exactly the limit refused',
    'c4: rung 5B: a binary file not refused',
    'c4: rung: the wrong rung rule',
    'c4: hard checks: only the first run is read',
    'c4: noise floor: the sd, not the standard error',
    'c4: noise floor: population sd of the differences',
    'c4: noise floor: items paired by order, not by key',
    'c4: noise floor: direction min ignored',
    'c4: noise floor: exactly the bar passes',
    'c4: noise floor: one re-run accepted',
    'c4: noise floor: one item accepted',
    'c4: noise floor: different item sets compared',
    'c4: scope: a committed link under harness/ passes (R7)',
    'c4: item check: an item that never passed counts as broken',
    'c4: item check: exactly the allowance refused',
    'c4: item check: different item sets compared',
    'c4: item check: re-runs over different items accepted',
    'c4: noise floor: the old floor of margin/2 under sigma_run',
    'c4: noise floor: population sd of the re-runs',
    "c4: noise floor: the run spread not moved to the unseen set's size",
    'c4: noise floor: the item ratio upside down',
    'c4: noise floor: the item ratio without the square root',
    'c4: noise floor: the run term counted once, not twice',
    'c4: noise floor: the item standard error dropped',
    'c4: noise floor: one sigma, not two',
    'c4: noise floor: the fixed margin dropped',
    'c4: noise floor: margin and 2 sigma added',
    'c4: noise floor: a bad check item count accepted',
    'c4: item check: no minimum allowance of 1',
    'c4: item check: halves round to even',
    'c4: item check: float rounding (R3)',
    'c4: item check: only the first and last re-run compared',
    'c4: item check: only neighbouring re-runs compared',
    'c4: item check: flips counted once per item, not per pair',
    'c4: item check: divided by the items, not by pairs x items',
    'c4: budget: the file count not checked',
    'c4: budget: exactly the file budget refused',
    'c4: budget: a 5A library over the file budget gives the 5B reason',
    'c4: budget: a 5A library over the size budget gives the 5B reason',
    'c4: scope: Claude settings under harness/ pass (L1)',
    'c4: scope: .Claude in another case passes',
    'c4: scope: only a top-level .claude refused',
    'rg: paired: condition 1 (mean d > 0) dropped',
    'rg: paired: condition 2 (the noise floor passed) dropped',
    'rg: paired: condition 3 (the sign test) dropped',
    'rg: paired: ties counted in the sign test',
    'rg: paired: all ties not refused as ties',
    'rg: paired: fewer than 5 changed items go to the sign test',
    'rg: paired: five changed items are too few',
    'rg: sign test: P(X > k), not P(X >= k)',
    'rg: headroom: the band edges count as outside',
    "rg: headroom: a min loop's sides not swapped",
    'rg: noise floor: the run spread not divided by sqrt(R)',
    "rg: smallest gain: one run term, not the gate's two",
    'rg: paired: float pseudo-ties count as gains',
    'rg: paired: a mean of float error counts as better',
    'rg: headroom: the low edge counts as outside',
    'rg: headroom: the high edge counts as outside',
    "rg: paired: a min loop's differences not flipped",
    'c9fix: U-3: the too-few line names the wrong minimum',
]
OTHER_FILE_LABELS = ["c5a: hard checks: the first run's checks are skipped", "c5a: item check: skipped on 5B",
                     "c5a: item check: run on 5A too", "rg: run spec: 4 runs per candidate accepted",
                     "rg: summary: no warning when the paired check can never pass"]


def test_the_gates_module_exports_exactly_the_34_names():
    assert loop_gates.__all__ == EXPORTS + D2_EXPORTS + D4_EXPORTS + D5_EXPORTS + D6_EXPORTS and len(EXPORTS) == 34
    assert all(hasattr(loop_gates, name) for name in EXPORTS + D2_EXPORTS + D4_EXPORTS + D5_EXPORTS + D6_EXPORTS)
    assert loop_gates.OUTER_RULES_VERSION == 3  # 5.2 D4: the outer loop; D6: the worn advice


def test_the_import_is_one_way_and_nothing_is_re_exported():
    tree = ast.parse((ROOT / LOOPS_FILE).read_text(encoding="utf-8"))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                for alias in node.names} | {node.module for node in ast.walk(tree)
                                             if isinstance(node, ast.ImportFrom) and node.module}
    assert not any("loop_gates" in name for name in imported)
    moved = [*EXPORTS, "_n", "_finite", "_check_repeats", "_percent"]
    assert [name for name in moved if hasattr(loops, name)] == []  # one name per function: no second copy
    assert loops.HARNESS == "harness/" and loops.SKILLS == "harness/skills/" and callable(loops.harness_line_counts)


def test_the_planted_bugs_moved_with_nothing_lost():
    later = [m for m in mc.MUTANTS if m[3].startswith(LATER)]
    on_gates = [m for m in mc.MUTANTS if m[0] == GATES_FILE]
    on_loops = [m for m in mc.MUTANTS if m[0] == LOOPS_FILE]
    assert len(mc.MUTANTS) == MUTANTS_BEFORE_D1 + len(later)  # nothing lost by the move
    assert len(MOVED_LABELS) == 70 == len(set(MOVED_LABELS))
    assert {m[3] for m in on_gates if not m[3].startswith(LATER)} == set(MOVED_LABELS) | D5_MOVED
    assert len(on_gates) == 70 + len(D5_MOVED) + sum(1 for m in later if m[0] == GATES_FILE)
    assert len([m for m in on_loops if not m[3].startswith(LATER)]) == 74


def test_every_moved_and_re_pointed_planted_bug_applies_exactly_once():
    others = [m for m in mc.MUTANTS if m[3] in OTHER_FILE_LABELS]
    assert len(others) == 5 and {m[0] for m in others} == {"core/agents/loop_runner.py", "core/agents/loop_wiring.py"}
    assert all("loop_gates." in (m[1] if isinstance(m[1], str) else "".join(m[1])) for m in others)
    moved = [m for m in mc.MUTANTS if m[0] in (GATES_FILE, LOOPS_FILE) and not m[3].startswith(LATER)]
    assert len(moved) == 144 + len(D5_MOVED)
    assert mc.check_mutants(moved + others, ROOT) == ([], [])
