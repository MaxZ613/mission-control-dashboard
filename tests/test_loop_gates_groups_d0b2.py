"""Stage 5.2 D0b part 2 (docs/briefs/s5-2-d0b2-grouped-gates.md): grouped (cluster-robust) noise floor and paired gate.

The gates learn which unseen items belong together (for the tests loop: the planted bugs of one module) and treat each
group as one piece of evidence. Nothing is switched on: with no groups every number is bit-identical to the gates
before this step, pinned here by golden values taken from the base commit's `loop_gates.py` (0c284b5) on fixed inputs,
both directions and repeats 1 to 3."""

import dataclasses
import math
import random
import statistics

import importlib.util

import pytest

from core.agents import loop_gates as lg
from core.agents.loops import LoopError
from helpers import ROOT

CANARY = "CANARY-group-label-7f3e"  # a label that must never leave the gates


def cases():
    """The fixed inputs the golden values were taken on (identical to the generator's)."""
    a_parent = {f"a{i}": v for i, v in enumerate([0.5, 0.25, 0.75, 0.6, 0.4, 0.55, 0.3, 0.45])}
    a_cand = {f"a{i}": v for i, v in enumerate([0.7, 0.35, 0.7, 0.9, 0.5, 0.55, 0.45, 0.65])}
    b_parent = {f"b{i:02d}": 3.0 + (i % 5) * 0.7 for i in range(12)}
    b_cand = {k: v - (0.4 if i % 3 else -0.2) for i, (k, v) in enumerate(b_parent.items())}
    rng = random.Random(20261126)
    c_parent = {f"m{i % 8}/bug{i:03d}": rng.random() for i in range(103)}
    c_cand = {k: min(1.0, v + rng.uniform(-0.1, 0.3)) for k, v in c_parent.items()}
    return {"A": (a_parent, a_cand, [0.61, 0.66, 0.6], 8, 0.05),
            "B": (b_parent, b_cand, [4.1, 3.9, 4.4, 4.0], 20, 0.1),
            "C": (c_parent, c_cand, [0.67, 0.72, 0.62], 112, 0.05),
            "D": ({"x1": 0.2, "x2": 0.4, "x3": 0.6, "x4": 0.8, "x5": 0.5},
                  {"x1": 0.3, "x2": 0.6, "x3": 0.6, "x4": 0.9, "x5": 0.7}, [0.5, 0.55], 5, 0.02),
            "E": ({"y1": 0.1, "y2": 0.2, "y3": 0.3}, {"y1": 0.1, "y2": 0.2, "y3": 0.3}, [0.2, 0.3, 0.25], 3, 0.05)}


# Golden values: the base commit's gates (0c284b5) on cases(), taken by the D0b2 generator before any change.
# Keys: ("nf", case, direction, repeats) -> (NoiseFloor fields, passed, reason, numbers); ("svg", ...) -> the
# smallest visible gain; ("paired", case, direction, noise_floor_passed) -> (passed, reason, numbers).
GOLDEN = {
    ('nf', 'A', 'max', 1): ((0.125, 0.040089186286863664, 0.03214550253664321, 0.03214550253664321, 0.060611958587472876, 3, 0.12122391717494575, 8, 1), True, 'Better by 0.125, more than the noise (0.121)', {'improvement': 0.125, 'bar': 0.12122391717494575, 'se_items': 0.040089186286863664, 'sigma_run': 0.03214550253664321, 'sigma_scaled': 0.03214550253664321, 'sigma': 0.060611958587472876, 'k': 3, 'items': 8, 'repeats': 1}),
    ('svg', 'A', 'max', 1): 0.0909212113132391,
    ('nf', 'A', 'max', 2): ((0.125, 0.040089186286863664, 0.03214550253664321, 0.022730302828309776, 0.05138556402800491, 3, 0.10277112805600983, 8, 2), True, 'Better by 0.125, more than the noise (0.103)', {'improvement': 0.125, 'bar': 0.10277112805600983, 'se_items': 0.040089186286863664, 'sigma_run': 0.03214550253664321, 'sigma_scaled': 0.022730302828309776, 'sigma': 0.05138556402800491, 'k': 3, 'items': 8, 'repeats': 2}),
    ('svg', 'A', 'max', 2): 0.06429100507328642,
    ('nf', 'A', 'max', 3): ((0.125, 0.040089186286863664, 0.03214550253664321, 0.018559214542766756, 0.04791692546513964, 3, 0.09583385093027928, 8, 3), True, 'Better by 0.125, more than the noise (0.096)', {'improvement': 0.125, 'bar': 0.09583385093027928, 'se_items': 0.040089186286863664, 'sigma_run': 0.03214550253664321, 'sigma_scaled': 0.018559214542766756, 'sigma': 0.04791692546513964, 'k': 3, 'items': 8, 'repeats': 3}),
    ('svg', 'A', 'max', 3): 0.05249338582674545,
    ('paired', 'A', 'max', True): (False, 'Not better on enough days: 6 of 7 changed ones (chance alone would do this 6.3% of the time; 5% or less needed)', {'mean_diff': 0.125, 'better': 6, 'worse': 1, 'ties': 1, 'changed': 7, 'items': 8, 'p': 0.0625}),
    ('paired', 'A', 'max', False): (False, 'Better on average (+0.125 per day), but within the noise', {'mean_diff': 0.125, 'better': 6, 'worse': 1, 'ties': 1, 'changed': 7, 'items': 8}),
    ('nf', 'A', 'min', 1): ((-0.125, 0.040089186286863664, 0.03214550253664321, 0.03214550253664321, 0.060611958587472876, 3, 0.12122391717494575, 8, 1), False, 'Not better: within noise (0.121)', {'improvement': -0.125, 'bar': 0.12122391717494575, 'se_items': 0.040089186286863664, 'sigma_run': 0.03214550253664321, 'sigma_scaled': 0.03214550253664321, 'sigma': 0.060611958587472876, 'k': 3, 'items': 8, 'repeats': 1}),
    ('svg', 'A', 'min', 1): 0.0909212113132391,
    ('nf', 'A', 'min', 2): ((-0.125, 0.040089186286863664, 0.03214550253664321, 0.022730302828309776, 0.05138556402800491, 3, 0.10277112805600983, 8, 2), False, 'Not better: within noise (0.103)', {'improvement': -0.125, 'bar': 0.10277112805600983, 'se_items': 0.040089186286863664, 'sigma_run': 0.03214550253664321, 'sigma_scaled': 0.022730302828309776, 'sigma': 0.05138556402800491, 'k': 3, 'items': 8, 'repeats': 2}),
    ('svg', 'A', 'min', 2): 0.06429100507328642,
    ('nf', 'A', 'min', 3): ((-0.125, 0.040089186286863664, 0.03214550253664321, 0.018559214542766756, 0.04791692546513964, 3, 0.09583385093027928, 8, 3), False, 'Not better: within noise (0.096)', {'improvement': -0.125, 'bar': 0.09583385093027928, 'se_items': 0.040089186286863664, 'sigma_run': 0.03214550253664321, 'sigma_scaled': 0.018559214542766756, 'sigma': 0.04791692546513964, 'k': 3, 'items': 8, 'repeats': 3}),
    ('svg', 'A', 'min', 3): 0.05249338582674545,
    ('paired', 'A', 'min', True): (False, 'Not better on average (-0.125 per day)', {'mean_diff': -0.125, 'better': 1, 'worse': 6, 'ties': 1, 'changed': 7, 'items': 8}),
    ('paired', 'A', 'min', False): (False, 'Not better on average (-0.125 per day)', {'mean_diff': -0.125, 'better': 1, 'worse': 6, 'ties': 1, 'changed': 7, 'items': 8}),
    ('nf', 'B', 'max', 1): ((-0.20000000000000004, 0.08528028654224423, 0.21602468994692886, 0.27888667551135876, 0.40351986670829865, 4, 0.8070397334165973, 12, 1), False, 'Not better: within noise (0.807)', {'improvement': -0.20000000000000004, 'bar': 0.8070397334165973, 'se_items': 0.08528028654224423, 'sigma_run': 0.21602468994692886, 'sigma_scaled': 0.27888667551135876, 'sigma': 0.40351986670829865, 'k': 4, 'items': 12, 'repeats': 1}),
    ('svg', 'B', 'max', 1): 0.7888106377466162,
    ('nf', 'B', 'max', 2): ((-0.20000000000000004, 0.08528028654224423, 0.21602468994692886, 0.19720265943665402, 0.2916341973268999, 4, 0.5832683946537998, 12, 2), False, 'Not better: within noise (0.583)', {'improvement': -0.20000000000000004, 'bar': 0.5832683946537998, 'se_items': 0.08528028654224423, 'sigma_run': 0.21602468994692886, 'sigma_scaled': 0.19720265943665402, 'sigma': 0.2916341973268999, 'k': 4, 'items': 12, 'repeats': 2}),
    ('svg', 'B', 'max', 2): 0.5577733510227175,
    ('nf', 'B', 'max', 3): ((-0.20000000000000004, 0.08528028654224423, 0.21602468994692886, 0.1610152971798828, 0.24315546287217, 4, 0.48631092574434, 12, 3), False, 'Not better: within noise (0.486)', {'improvement': -0.20000000000000004, 'bar': 0.48631092574434, 'se_items': 0.08528028654224423, 'sigma_run': 0.21602468994692886, 'sigma_scaled': 0.1610152971798828, 'sigma': 0.24315546287217, 'k': 4, 'items': 12, 'repeats': 3}),
    ('svg', 'B', 'max', 3): 0.45542003404264925,
    ('paired', 'B', 'max', True): (False, 'Not better on average (-0.200 per day)', {'mean_diff': -0.20000000000000004, 'better': 4, 'worse': 8, 'ties': 0, 'changed': 12, 'items': 12}),
    ('paired', 'B', 'max', False): (False, 'Not better on average (-0.200 per day)', {'mean_diff': -0.20000000000000004, 'better': 4, 'worse': 8, 'ties': 0, 'changed': 12, 'items': 12}),
    ('nf', 'B', 'min', 1): ((0.20000000000000004, 0.08528028654224423, 0.21602468994692886, 0.27888667551135876, 0.40351986670829865, 4, 0.8070397334165973, 12, 1), False, 'Better by 0.200: within noise (0.807)', {'improvement': 0.20000000000000004, 'bar': 0.8070397334165973, 'se_items': 0.08528028654224423, 'sigma_run': 0.21602468994692886, 'sigma_scaled': 0.27888667551135876, 'sigma': 0.40351986670829865, 'k': 4, 'items': 12, 'repeats': 1}),
    ('svg', 'B', 'min', 1): 0.7888106377466162,
    ('nf', 'B', 'min', 2): ((0.20000000000000004, 0.08528028654224423, 0.21602468994692886, 0.19720265943665402, 0.2916341973268999, 4, 0.5832683946537998, 12, 2), False, 'Better by 0.200: within noise (0.583)', {'improvement': 0.20000000000000004, 'bar': 0.5832683946537998, 'se_items': 0.08528028654224423, 'sigma_run': 0.21602468994692886, 'sigma_scaled': 0.19720265943665402, 'sigma': 0.2916341973268999, 'k': 4, 'items': 12, 'repeats': 2}),
    ('svg', 'B', 'min', 2): 0.5577733510227175,
    ('nf', 'B', 'min', 3): ((0.20000000000000004, 0.08528028654224423, 0.21602468994692886, 0.1610152971798828, 0.24315546287217, 4, 0.48631092574434, 12, 3), False, 'Better by 0.200: within noise (0.486)', {'improvement': 0.20000000000000004, 'bar': 0.48631092574434, 'se_items': 0.08528028654224423, 'sigma_run': 0.21602468994692886, 'sigma_scaled': 0.1610152971798828, 'sigma': 0.24315546287217, 'k': 4, 'items': 12, 'repeats': 3}),
    ('svg', 'B', 'min', 3): 0.45542003404264925,
    ('paired', 'B', 'min', True): (False, 'Not better on enough days: 8 of 12 changed ones (chance alone would do this 19.4% of the time; 5% or less needed)', {'mean_diff': 0.20000000000000004, 'better': 8, 'worse': 4, 'ties': 0, 'changed': 12, 'items': 12, 'p': 0.19384765625}),
    ('paired', 'B', 'min', False): (False, 'Better on average (+0.200 per day), but within the noise', {'mean_diff': 0.20000000000000004, 'better': 8, 'worse': 4, 'ties': 0, 'changed': 12, 'items': 12}),
    ('nf', 'C', 'max', 1): ((0.09720250583256013, 0.01184175400957776, 0.04999999999999999, 0.052138724590670094, 0.07468012012515006, 3, 0.14936024025030012, 103, 1), False, 'Better by 0.097: within noise (0.149)', {'improvement': 0.09720250583256013, 'bar': 0.14936024025030012, 'se_items': 0.01184175400957776, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.052138724590670094, 'sigma': 0.07468012012515006, 'k': 3, 'items': 103, 'repeats': 1}),
    ('svg', 'C', 'max', 1): 0.1474705828819225,
    ('nf', 'C', 'max', 2): ((0.09720250583256013, 0.01184175400957776, 0.04999999999999999, 0.03686764572048062, 0.053466566562339654, 3, 0.10693313312467931, 103, 2), False, 'Better by 0.097: within noise (0.107)', {'improvement': 0.09720250583256013, 'bar': 0.10693313312467931, 'se_items': 0.01184175400957776, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.03686764572048062, 'sigma': 0.053466566562339654, 'k': 3, 'items': 103, 'repeats': 2}),
    ('svg', 'C', 'max', 2): 0.10427744918134017,
    ('nf', 'C', 'max', 3): ((0.09720250583256013, 0.01184175400957776, 0.04999999999999999, 0.03010230667762714, 0.04418738363663526, 3, 0.08837476727327052, 103, 3), True, 'Better by 0.097, more than the noise (0.088)', {'improvement': 0.09720250583256013, 'bar': 0.08837476727327052, 'se_items': 0.01184175400957776, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.03010230667762714, 'sigma': 0.04418738363663526, 'k': 3, 'items': 103, 'repeats': 3}),
    ('svg', 'C', 'max', 3): 0.08514218072442897,
    ('paired', 'C', 'max', True): (True, 'Better on 76 of 103 changed days (chance alone would do this under 0.1% of the time; 5% or less needed)', {'mean_diff': 0.09720250583256013, 'better': 76, 'worse': 27, 'ties': 0, 'changed': 103, 'items': 103, 'p': 7.228990895865279e-07}),
    ('paired', 'C', 'max', False): (False, 'Better on average (+0.097 per day), but within the noise', {'mean_diff': 0.09720250583256013, 'better': 76, 'worse': 27, 'ties': 0, 'changed': 103, 'items': 103}),
    ('nf', 'C', 'min', 1): ((-0.09720250583256013, 0.01184175400957776, 0.04999999999999999, 0.052138724590670094, 0.07468012012515006, 3, 0.14936024025030012, 103, 1), False, 'Not better: within noise (0.149)', {'improvement': -0.09720250583256013, 'bar': 0.14936024025030012, 'se_items': 0.01184175400957776, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.052138724590670094, 'sigma': 0.07468012012515006, 'k': 3, 'items': 103, 'repeats': 1}),
    ('svg', 'C', 'min', 1): 0.1474705828819225,
    ('nf', 'C', 'min', 2): ((-0.09720250583256013, 0.01184175400957776, 0.04999999999999999, 0.03686764572048062, 0.053466566562339654, 3, 0.10693313312467931, 103, 2), False, 'Not better: within noise (0.107)', {'improvement': -0.09720250583256013, 'bar': 0.10693313312467931, 'se_items': 0.01184175400957776, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.03686764572048062, 'sigma': 0.053466566562339654, 'k': 3, 'items': 103, 'repeats': 2}),
    ('svg', 'C', 'min', 2): 0.10427744918134017,
    ('nf', 'C', 'min', 3): ((-0.09720250583256013, 0.01184175400957776, 0.04999999999999999, 0.03010230667762714, 0.04418738363663526, 3, 0.08837476727327052, 103, 3), False, 'Not better: within noise (0.088)', {'improvement': -0.09720250583256013, 'bar': 0.08837476727327052, 'se_items': 0.01184175400957776, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.03010230667762714, 'sigma': 0.04418738363663526, 'k': 3, 'items': 103, 'repeats': 3}),
    ('svg', 'C', 'min', 3): 0.08514218072442897,
    ('paired', 'C', 'min', True): (False, 'Not better on average (-0.097 per day)', {'mean_diff': -0.09720250583256013, 'better': 27, 'worse': 76, 'ties': 0, 'changed': 103, 'items': 103}),
    ('paired', 'C', 'min', False): (False, 'Not better on average (-0.097 per day)', {'mean_diff': -0.09720250583256013, 'better': 27, 'worse': 76, 'ties': 0, 'changed': 103, 'items': 103}),
    ('nf', 'D', 'max', 1): ((0.11999999999999997, 0.0374165738677394, 0.03535533905932741, 0.03535533905932741, 0.062449979983984015, 2, 0.12489995996796803, 5, 1), False, 'Better by 0.120: within noise (0.125)', {'improvement': 0.11999999999999997, 'bar': 0.12489995996796803, 'se_items': 0.0374165738677394, 'sigma_run': 0.03535533905932741, 'sigma_scaled': 0.03535533905932741, 'sigma': 0.062449979983984015, 'k': 2, 'items': 5, 'repeats': 1}),
    ('svg', 'D', 'max', 1): 0.1000000000000001,
    ('nf', 'D', 'max', 2): ((0.11999999999999997, 0.0374165738677394, 0.03535533905932741, 0.025000000000000022, 0.05147815070493501, 2, 0.10295630140987003, 5, 2), True, 'Better by 0.120, more than the noise (0.103)', {'improvement': 0.11999999999999997, 'bar': 0.10295630140987003, 'se_items': 0.0374165738677394, 'sigma_run': 0.03535533905932741, 'sigma_scaled': 0.025000000000000022, 'sigma': 0.05147815070493501, 'k': 2, 'items': 5, 'repeats': 2}),
    ('svg', 'D', 'max', 2): 0.07071067811865482,
    ('nf', 'D', 'max', 3): ((0.11999999999999997, 0.0374165738677394, 0.03535533905932741, 0.020412414523193173, 0.047258156262526094, 2, 0.09451631252505219, 5, 3), True, 'Better by 0.120, more than the noise (0.095)', {'improvement': 0.11999999999999997, 'bar': 0.09451631252505219, 'se_items': 0.0374165738677394, 'sigma_run': 0.03535533905932741, 'sigma_scaled': 0.020412414523193173, 'sigma': 0.047258156262526094, 'k': 2, 'items': 5, 'repeats': 3}),
    ('svg', 'D', 'max', 3): 0.05773502691896264,
    ('paired', 'D', 'max', True): (False, 'Only 4 days changed between versions; at least 5 must change to tell it from luck', {'mean_diff': 0.11999999999999997, 'better': 4, 'worse': 0, 'ties': 1, 'changed': 4, 'items': 5}),
    ('paired', 'D', 'max', False): (False, 'Better on average (+0.120 per day), but within the noise', {'mean_diff': 0.11999999999999997, 'better': 4, 'worse': 0, 'ties': 1, 'changed': 4, 'items': 5}),
    ('nf', 'D', 'min', 1): ((-0.11999999999999997, 0.0374165738677394, 0.03535533905932741, 0.03535533905932741, 0.062449979983984015, 2, 0.12489995996796803, 5, 1), False, 'Not better: within noise (0.125)', {'improvement': -0.11999999999999997, 'bar': 0.12489995996796803, 'se_items': 0.0374165738677394, 'sigma_run': 0.03535533905932741, 'sigma_scaled': 0.03535533905932741, 'sigma': 0.062449979983984015, 'k': 2, 'items': 5, 'repeats': 1}),
    ('svg', 'D', 'min', 1): 0.1000000000000001,
    ('nf', 'D', 'min', 2): ((-0.11999999999999997, 0.0374165738677394, 0.03535533905932741, 0.025000000000000022, 0.05147815070493501, 2, 0.10295630140987003, 5, 2), False, 'Not better: within noise (0.103)', {'improvement': -0.11999999999999997, 'bar': 0.10295630140987003, 'se_items': 0.0374165738677394, 'sigma_run': 0.03535533905932741, 'sigma_scaled': 0.025000000000000022, 'sigma': 0.05147815070493501, 'k': 2, 'items': 5, 'repeats': 2}),
    ('svg', 'D', 'min', 2): 0.07071067811865482,
    ('nf', 'D', 'min', 3): ((-0.11999999999999997, 0.0374165738677394, 0.03535533905932741, 0.020412414523193173, 0.047258156262526094, 2, 0.09451631252505219, 5, 3), False, 'Not better: within noise (0.095)', {'improvement': -0.11999999999999997, 'bar': 0.09451631252505219, 'se_items': 0.0374165738677394, 'sigma_run': 0.03535533905932741, 'sigma_scaled': 0.020412414523193173, 'sigma': 0.047258156262526094, 'k': 2, 'items': 5, 'repeats': 3}),
    ('svg', 'D', 'min', 3): 0.05773502691896264,
    ('paired', 'D', 'min', True): (False, 'Not better on average (-0.120 per day)', {'mean_diff': -0.11999999999999997, 'better': 0, 'worse': 4, 'ties': 1, 'changed': 4, 'items': 5}),
    ('paired', 'D', 'min', False): (False, 'Not better on average (-0.120 per day)', {'mean_diff': -0.11999999999999997, 'better': 0, 'worse': 4, 'ties': 1, 'changed': 4, 'items': 5}),
    ('nf', 'E', 'max', 1): ((0.0, 0.0, 0.04999999999999999, 0.04999999999999999, 0.07071067811865474, 3, 0.14142135623730948, 3, 1), False, 'Not better: within noise (0.141)', {'improvement': 0.0, 'bar': 0.14142135623730948, 'se_items': 0.0, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.04999999999999999, 'sigma': 0.07071067811865474, 'k': 3, 'items': 3, 'repeats': 1}),
    ('svg', 'E', 'max', 1): 0.14142135623730948,
    ('nf', 'E', 'max', 2): ((0.0, 0.0, 0.04999999999999999, 0.03535533905932737, 0.04999999999999999, 3, 0.09999999999999998, 3, 2), False, 'Not better: within noise (0.100)', {'improvement': 0.0, 'bar': 0.09999999999999998, 'se_items': 0.0, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.03535533905932737, 'sigma': 0.04999999999999999, 'k': 3, 'items': 3, 'repeats': 2}),
    ('svg', 'E', 'max', 2): 0.09999999999999998,
    ('nf', 'E', 'max', 3): ((0.0, 0.0, 0.04999999999999999, 0.028867513459481284, 0.0408248290463863, 3, 0.0816496580927726, 3, 3), False, 'Not better: within noise (0.082)', {'improvement': 0.0, 'bar': 0.0816496580927726, 'se_items': 0.0, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.028867513459481284, 'sigma': 0.0408248290463863, 'k': 3, 'items': 3, 'repeats': 3}),
    ('svg', 'E', 'max', 3): 0.0816496580927726,
    ('paired', 'E', 'max', True): (False, 'All ties: no day scored differently', {'mean_diff': 0.0, 'better': 0, 'worse': 0, 'ties': 3, 'changed': 0, 'items': 3}),
    ('paired', 'E', 'max', False): (False, 'All ties: no day scored differently', {'mean_diff': 0.0, 'better': 0, 'worse': 0, 'ties': 3, 'changed': 0, 'items': 3}),
    ('nf', 'E', 'min', 1): ((0.0, 0.0, 0.04999999999999999, 0.04999999999999999, 0.07071067811865474, 3, 0.14142135623730948, 3, 1), False, 'Not better: within noise (0.141)', {'improvement': 0.0, 'bar': 0.14142135623730948, 'se_items': 0.0, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.04999999999999999, 'sigma': 0.07071067811865474, 'k': 3, 'items': 3, 'repeats': 1}),
    ('svg', 'E', 'min', 1): 0.14142135623730948,
    ('nf', 'E', 'min', 2): ((0.0, 0.0, 0.04999999999999999, 0.03535533905932737, 0.04999999999999999, 3, 0.09999999999999998, 3, 2), False, 'Not better: within noise (0.100)', {'improvement': 0.0, 'bar': 0.09999999999999998, 'se_items': 0.0, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.03535533905932737, 'sigma': 0.04999999999999999, 'k': 3, 'items': 3, 'repeats': 2}),
    ('svg', 'E', 'min', 2): 0.09999999999999998,
    ('nf', 'E', 'min', 3): ((0.0, 0.0, 0.04999999999999999, 0.028867513459481284, 0.0408248290463863, 3, 0.0816496580927726, 3, 3), False, 'Not better: within noise (0.082)', {'improvement': 0.0, 'bar': 0.0816496580927726, 'se_items': 0.0, 'sigma_run': 0.04999999999999999, 'sigma_scaled': 0.028867513459481284, 'sigma': 0.0408248290463863, 'k': 3, 'items': 3, 'repeats': 3}),
    ('svg', 'E', 'min', 3): 0.0816496580927726,
    ('paired', 'E', 'min', True): (False, 'All ties: no day scored differently', {'mean_diff': 0.0, 'better': 0, 'worse': 0, 'ties': 3, 'changed': 0, 'items': 3}),
    ('paired', 'E', 'min', False): (False, 'All ties: no day scored differently', {'mean_diff': 0.0, 'better': 0, 'worse': 0, 'ties': 3, 'changed': 0, 'items': 3}),
}


def grouped(sizes, gains, *, base=0.5, noise=None, prefix="mod"):
    """Unseen items in groups of the given sizes: parent `base`, candidate `base + gain of its group` (+ an optional
    per-item wobble `noise(group, j)`). Returns (parent, candidate, groups) keyed '<group>/bug<j>'."""
    parent, candidate, groups = {}, {}, {}
    for g, (size, gain) in enumerate(zip(sizes, gains)):
        for j in range(size):
            key = f"{prefix}{g}/bug{j:02d}"
            parent[key] = base
            candidate[key] = base + gain + (noise(g, j) if noise else 0.0)
            groups[key] = f"{prefix}{g}"
    return parent, candidate, groups


def per_module(gains, base=0.5):
    """The same gains with one item per module (today's per-module items)."""
    return ({f"m{g}": base for g in range(len(gains))}, {f"m{g}": base + d for g, d in enumerate(gains)})


SIGMA_RUN_RERUNS = [0.6, 0.652, 0.704]  # sample sd 0.052, the run noise part 1 found consistent with the real loop
REAL_SIZES = [12, 13, 13, 13, 13, 13, 13, 13]  # part 1's real shape: 8 unseen modules, 103 planted bugs
assert sum(REAL_SIZES) == 103


# --- (1) no groups: bit-identical to the gates before this step ---------------------------------------------------------
@pytest.mark.parametrize("name", list("ABCDE"))
@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_without_groups_the_noise_floor_is_bit_identical_to_the_base(name, direction, repeats):
    p, c, reruns, dev, margin = cases()[name]
    fields, passed, reason, numbers = GOLDEN[("nf", name, direction, repeats)]
    for extra in ({}, {"groups": None}, {"groups": None, "dev_groups": None}):
        nf = lg.noise_floor(p, c, reruns, dev_items=dev, margin=margin, direction=direction, repeats=repeats, **extra)
        assert dataclasses.astuple(nf)[:-2] == fields and nf.groups is None and nf.dev_groups_eff is None  # bit for bit
        g = lg.gate_noise_floor(p, c, reruns, dev_items=dev, margin=margin, direction=direction, repeats=repeats,
                                **extra)
        assert (g.passed, g.reason, dict(g.numbers)) == (passed, reason, numbers) and "groups" not in g.numbers
        sv = lg.smallest_visible_gain(reruns, dev_items=dev, unseen_items=len(p), margin=margin, repeats=repeats,
                                      **({} if not extra else {"dev_groups": None, "unseen_groups": None}))
        assert sv == GOLDEN[("svg", name, direction, repeats)]


@pytest.mark.parametrize("name", list("ABCDE"))
@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("passed", [True, False])
def test_without_groups_the_paired_gate_is_bit_identical_to_the_base(name, direction, passed):
    p, c, *_ = cases()[name]
    for extra in ({}, {"groups": None}):
        g = lg.gate_paired(p, c, noise_floor_passed=passed, direction=direction, noun="day", noun_plural="days",
                           **extra)
        assert (g.passed, g.reason, dict(g.numbers)) == GOLDEN[("paired", name, direction, passed)]


def test_the_golden_cases_cover_every_paired_outcome_and_both_noise_floor_outcomes():
    reasons = {v[1].split(":")[0].split(" (")[0] for k, v in GOLDEN.items() if k[0] == "paired"}
    assert {"All ties", "Better on average", "Only 4 days changed between versions; at least 5 must change to tell it "
            "from luck", "Not better on enough days", "Not better on average"} <= reasons
    assert any(v[0] is True for k, v in GOLDEN.items() if k[0] == "paired")
    assert {v[1] for k, v in GOLDEN.items() if k[0] == "nf"} == {True, False}


def test_a_noise_floor_built_the_old_way_still_works_and_has_no_groups():
    nf = lg.NoiseFloor(0.1, 0.02, 0.05, 0.05, 0.07, 3, 0.14, 8, 3)
    assert nf.groups is None and nf.repeats == 3


# --- (2) refusals ----------------------------------------------------------------------------------------------------------
def _real():
    return grouped(REAL_SIZES, [0.1, 0.2, -0.05, 0.15, 0.0, 0.3, 0.1, 0.05])


def _bad_groups():
    p, c, groups = _real()
    first = sorted(groups)[0]
    missing = dict(groups)
    del missing[first]
    return [
        (missing, "do not name exactly the scored items"),
        ({**groups, CANARY + "/extra-item": "mod0"}, "do not name exactly the scored items"),
        (list(groups.items()), "do not name exactly the scored items"),
        ("mod0", "do not name exactly the scored items"),
        ({**groups, first: ""}, "not a non-empty string"),
        ({**groups, first: 3}, "not a non-empty string"),
        ({**groups, first: None}, "not a non-empty string"),
        ({k: CANARY for k in groups}, "fewer than five groups"),
        ({k: f"m{int(v[3:]) % 4}" for k, v in groups.items()}, "fewer than five groups"),
    ]


@pytest.mark.parametrize("index", range(9))
def test_bad_groups_are_refused_by_every_grouped_gate(index):
    p, c, _ = _real()
    bad, words = _bad_groups()[index]
    with pytest.raises(LoopError, match=words) as info:
        lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", groups=bad, dev_groups=8)
    assert CANARY not in str(info.value) and "mod" not in str(info.value) and "bug" not in str(info.value)
    g = lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", groups=bad,
                            dev_groups=8)
    assert not g.passed and g.reason.startswith("Could not judge: ") and words in g.reason and CANARY not in g.reason
    g = lg.gate_paired(p, c, noise_floor_passed=True, direction="max", noun="bug", noun_plural="bugs", groups=bad)
    assert not g.passed and g.reason.startswith("Could not judge: ") and words in g.reason and CANARY not in g.reason
    assert dict(g.numbers) == {}


@pytest.mark.parametrize("check", [
    ({}, "as a count or as sizes"), ({"dev_groups": 8, "dev_group_sizes": [14] * 8}, "as a count or as sizes"),
    ({"dev_groups": 0}, "check group count"), ({"dev_groups": -1}, "check group count"),
    ({"dev_groups": True}, "check group count"), ({"dev_groups": 8.0}, "check group count"),
    ({"dev_groups": "8"}, "check group count"), ({"dev_groups": 113}, "check group count"),
    ({"dev_group_sizes": [14] * 7}, "check group sizes"), ({"dev_group_sizes": [14] * 7 + [15]}, "check group sizes"),
    ({"dev_group_sizes": [112, 0]}, "check group sizes"), ({"dev_group_sizes": [56, 56.0]}, "check group sizes"),
    ({"dev_group_sizes": [True] * 112}, "check group sizes"), ({"dev_group_sizes": []}, "check group sizes"),
    ({"dev_group_sizes": "14"}, "check group sizes"), ({"dev_group_sizes": {56: 1, 56.5: 2}}, "check group sizes"),
    ({"dev_group_sizes": [120, -8]}, "check group sizes")])
def test_the_check_groups_are_required_with_groups_as_a_count_or_sizes_that_fit_the_check_items(check):
    extra, words = check
    p, c, groups = _real()
    with pytest.raises(LoopError, match=words):
        lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", groups=groups, **extra)
    g = lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", groups=groups,
                            **extra)
    assert not g.passed and g.reason.startswith("Could not judge: ") and words in g.reason


def test_the_check_groups_may_be_one_or_as_many_as_the_check_items():
    p, c, groups = _real()
    for extra in ({"dev_groups": 1}, {"dev_groups": 112}, {"dev_group_sizes": [112]}, {"dev_group_sizes": [1] * 112},
                  {"dev_group_sizes": (100, 12)}):
        nf = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", groups=groups,
                            **extra)
        assert nf.groups == 8


@pytest.mark.parametrize("extra", [{"dev_groups": 8}, {"dev_group_sizes": [14] * 8}])
def test_check_groups_without_the_unseen_groups_are_refused(extra):
    p, c, _ = _real()
    with pytest.raises(LoopError, match="without the unseen items' groups"):
        lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", **extra)


@pytest.mark.parametrize("counts", [
    ({"dev_groups": 8}, "only one side"), ({"unseen_groups": 8}, "only one side"),
    ({"dev_group_sizes": [14] * 8}, "only one side"), ({"unseen_group_sizes": REAL_SIZES}, "only one side"),
    ({"dev_groups": 8, "unseen_groups": 1}, "unseen group count"),
    ({"dev_groups": 8, "unseen_groups": 4}, "unseen group count"),
    ({"dev_groups": 8, "unseen_group_sizes": [26, 26, 26, 25]}, "unseen group sizes"),
    ({"dev_groups": 8, "unseen_groups": 104}, "unseen group count"),
    ({"dev_groups": 113, "unseen_groups": 8}, "check group count"),
    ({"dev_groups": 0, "unseen_groups": 8}, "check group count"),
    ({"dev_groups": 8, "unseen_groups": True}, "unseen group count"),
    ({"dev_groups": 8.0, "unseen_groups": 8}, "check group count"),
    ({"dev_groups": 8, "unseen_group_sizes": [103]}, "unseen group sizes"),
    ({"dev_groups": 8, "unseen_group_sizes": REAL_SIZES[:-1]}, "unseen group sizes"),
    ({"dev_group_sizes": [14] * 7, "unseen_groups": 8}, "check group sizes"),
    ({"dev_groups": 8, "dev_group_sizes": [14] * 8, "unseen_groups": 8}, "as a count or as sizes"),
    ({"dev_groups": 8, "unseen_groups": 8, "unseen_group_sizes": REAL_SIZES}, "as a count or as sizes")])
def test_the_smallest_visible_gain_refuses_one_sided_or_out_of_range_groups(counts):
    extra, words = counts
    with pytest.raises(LoopError, match=words):
        lg.smallest_visible_gain(SIGMA_RUN_RERUNS, dev_items=112, unseen_items=103, margin=0.05, **extra)


# --- (3) the grouped noise floor -------------------------------------------------------------------------------------------
def test_the_cluster_se_matches_hand_worked_numbers():
    # d = 1, 2 | 3, 10 | 4 | 4 | 4: mean 4, residual sums -5, +5, 0, 0, 0, G = 5: sqrt(5/4 · 50) / 7
    ids = ["i1", "i2", "i3", "i4", "i5", "i6", "i7"]
    p = {k: 0.0 for k in ids}
    c = dict(zip(ids, [1.0, 2.0, 3.0, 10.0, 4.0, 4.0, 4.0]))
    nf = lg.noise_floor(p, c, [0.3, 0.3], dev_items=7, margin=0.01, direction="max",
                        groups=dict(zip(ids, "aabbcde")), dev_groups=5)
    assert nf.se_items == pytest.approx(math.sqrt(62.5) / 7, abs=1e-12) and nf.sigma_run == 0
    assert nf.bar == pytest.approx(2 * math.sqrt(62.5) / 7) and nf.improvement == 4.0 and nf.items == 7
    assert nf.groups == 5 and nf.dev_groups_eff == 5
    # d = 0, 0 | 3 | 6, 6 | 3 | 3: mean 3, sums -6, 0, +6, 0, 0, G = 5: sqrt(5/4 · 72) / 7
    p = {f"j{i}": 1.0 for i in range(7)}
    c = dict(zip(p, [1.0, 1.0, 4.0, 7.0, 7.0, 4.0, 4.0]))
    nf = lg.noise_floor(p, c, [0.3, 0.3], dev_items=7, margin=0.01, direction="max",
                        groups=dict(zip(p, "aabccde")), dev_groups=5)
    assert nf.se_items == pytest.approx(math.sqrt(90) / 7, abs=1e-12) and nf.groups == 5


@pytest.mark.parametrize("name", list("ABCD"))
@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_groups_of_one_item_give_todays_numbers(name, direction, repeats):
    p, c, reruns, dev, margin = cases()[name]
    today = lg.noise_floor(p, c, reruns, dev_items=dev, margin=margin, direction=direction, repeats=repeats)
    ones = lg.noise_floor(p, c, reruns, dev_items=dev, margin=margin, direction=direction, repeats=repeats,
                          groups={k: f"g-{k}" for k in p}, dev_groups=dev)
    assert abs(ones.se_items - today.se_items) <= 1e-12 and abs(ones.bar - today.bar) <= 1e-12
    assert ones.improvement == today.improvement and ones.sigma_scaled == today.sigma_scaled
    assert ones.groups == len(p) and ones.items == today.items


@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_identical_items_in_equal_groups_give_the_per_group_numbers(direction, repeats):
    # part 1's finding: per bug, clustered by module, carries exactly the information of the modules
    gains = [0.12, -0.03, 0.25, 0.07, 0.18, 0.0, 0.31, 0.09]
    sign = 1 if direction == "max" else -1
    p, c, groups = grouped([13] * 8, [sign * d for d in gains])
    mp, mc_ = per_module([sign * d for d in gains])
    # the check set is 8 modules of 13 too, so the item ratio (104/104) and the group ratio (8/8) agree
    bug = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=104, margin=1e-6, direction=direction, repeats=repeats,
                         groups=groups, dev_groups=8)
    module = lg.noise_floor(mp, mc_, SIGMA_RUN_RERUNS, dev_items=8, margin=1e-6, direction=direction, repeats=repeats)
    assert abs(bug.se_items - statistics.stdev(gains) / math.sqrt(8)) <= 1e-12
    assert abs(bug.se_items - module.se_items) <= 1e-12 and abs(bug.bar - module.bar) <= 1e-12
    assert abs(bug.improvement - module.improvement) <= 1e-12 and bug.sigma_scaled == module.sigma_scaled
    naive = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=104, margin=1e-6, direction=direction, repeats=repeats)
    assert naive.se_items < 0.3 * module.se_items  # counted as independent, 104 copies look far surer than 8 modules


REAL_G_EFF = 103 ** 2 / sum(n * n for n in REAL_SIZES)  # 10609 / 1327 = 7.9947: just under 8


def g_eff(sizes):
    return sum(sizes) ** 2 / sum(n * n for n in sizes)


@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_the_run_spread_is_moved_by_effective_groups_not_items(repeats):
    """Part 1's real shape (103 bugs over 8 modules of 12-13): σ_run_scaled = σ_run·sqrt(ratio)/√R, with the ratio the
    larger of G_eff,check/G_eff,unseen and the item ratio 112/103 (fix round R2: the item ratio is the floor)."""
    p, c, groups = _real()
    sigma_run = statistics.stdev(SIGMA_RUN_RERUNS)
    assert 7.99 < REAL_G_EFF < 8
    for extra, check in (({"dev_groups": 8}, 8), ({"dev_groups": 4}, 4), ({"dev_groups": 16}, 16),
                         ({"dev_group_sizes": [14] * 8}, 8), ({"dev_group_sizes": [12, 13, 13, 14, 14, 15, 15, 16]},
                                                               g_eff([12, 13, 13, 14, 14, 15, 15, 16])),
                         ({"dev_group_sizes": [70] + [6] * 7}, g_eff([70] + [6] * 7))):
        nf = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", repeats=repeats,
                            groups=groups, **extra)
        ratio = max(check / REAL_G_EFF, 112 / 103)
        assert nf.sigma_scaled == pytest.approx(sigma_run * math.sqrt(ratio) / math.sqrt(repeats), rel=1e-12)
        assert nf.sigma == pytest.approx(math.sqrt(nf.se_items ** 2 + 2 * nf.sigma_scaled ** 2), rel=1e-12)
        assert nf.bar == max(0.05, 2 * nf.sigma) and nf.items == 103 and nf.repeats == repeats and nf.groups == 8
    naive = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", repeats=repeats)
    assert naive.sigma_scaled == pytest.approx(sigma_run * math.sqrt(112 / 103) / math.sqrt(repeats), rel=1e-12)


def test_equal_check_sizes_and_a_bare_count_give_the_same_numbers():
    p, c, groups = _real()
    kw = dict(dev_items=112, margin=0.05, direction="max", repeats=2, groups=groups)
    assert lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_groups=8, **kw) == \
        lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_group_sizes=[14] * 8, **kw)


@pytest.mark.parametrize("repeats", [1, 3])
def test_the_run_term_matches_simulated_module_shared_run_noise_on_very_uneven_groups(repeats):
    """Behaviour, not formula: simulate runs whose noise is shared within a module (one draw per module per run) on a
    very uneven unseen set (one module of 40 bugs, seven of 3) and an uneven check set. The gate's σ_run_scaled, fed
    the simulated check runs' spread, must match the simulated spread of the unseen item mean; the raw group count
    would be about 1.6 times too small here (G_eff 2.24 against G = 8)."""
    rng = random.Random(4242)
    unseen, check = [40] + [3] * 7, [30, 30, 10, 10, 10, 10, 6, 6]
    s = 0.1

    def run_mean(sizes):  # the item-weighted mean of one run's module-shared noise, averaged over R runs
        return statistics.fmean(sum(n * rng.gauss(0, s) for n in sizes) / sum(sizes) for _ in range(repeats))

    check_runs = [sum(n * rng.gauss(0, s) for n in check) / sum(check) for _ in range(6000)]  # single runs, as K is
    unseen_sd = statistics.stdev(run_mean(unseen) for _ in range(6000))
    p, c, groups = grouped(unseen, [0.1] * 8)
    nf = lg.noise_floor(p, c, check_runs, dev_items=sum(check), margin=1e-6, direction="max", repeats=repeats,
                        groups=groups, dev_group_sizes=check)
    assert nf.sigma_scaled == pytest.approx(unseen_sd, rel=0.04)
    raw = nf.sigma_run * math.sqrt(len(check) / len(unseen)) / math.sqrt(repeats)  # sqrt(8/8): the plain count
    assert raw < 0.75 * unseen_sd
    assert nf.sigma_scaled == pytest.approx(nf.sigma_run * math.sqrt(g_eff(check) / g_eff(unseen)) / math.sqrt(repeats),
                                            rel=1e-12)


def test_the_improvement_weighs_a_group_by_its_item_count():
    p, c, groups = grouped([1, 3, 1, 1, 2], [0.8, 0.0, 0.0, 0.0, 0.0])
    nf = lg.noise_floor(p, c, [0.2, 0.25], dev_items=8, margin=0.01, direction="max", groups=groups, dev_groups=5)
    assert nf.improvement == pytest.approx(0.1)  # 0.8 over 8 items, not 0.8 over 5 groups


@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_a_min_loop_is_a_max_loop_with_the_versions_swapped(repeats):
    p, c, groups = _real()
    as_min = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="min", repeats=repeats,
                            groups=groups, dev_groups=8)
    as_max = lg.noise_floor(c, p, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", repeats=repeats,
                            groups=groups, dev_groups=8)
    assert as_min == as_max and as_min.improvement < 0


def test_label_names_and_the_mapping_order_change_nothing():
    p, c, groups = grouped(REAL_SIZES, [0.1, 0.2, -0.05, 0.15, 0.0, 0.3, 0.1, 0.05],
                           noise=lambda g, j: ((g * 7 + j * 3) % 5 - 2) * 0.01)
    renamed = {k: f"zz-{99 - int(v[3:])}" for k, v in groups.items()}
    reordered = dict(reversed(list(groups.items())))
    kw = dict(dev_items=112, margin=0.05, direction="max", repeats=2, dev_groups=8)
    first = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, groups=groups, **kw)
    assert lg.noise_floor(p, c, SIGMA_RUN_RERUNS, groups=renamed, **kw) == first
    assert lg.noise_floor(p, c, SIGMA_RUN_RERUNS, groups=reordered, **kw) == first
    pk = dict(noise_floor_passed=True, direction="max", noun="bug", noun_plural="bugs")
    one = lg.gate_paired(p, c, groups=groups, **pk)
    assert lg.gate_paired(p, c, groups=renamed, **pk) == one == lg.gate_paired(p, c, groups=reordered, **pk)


@pytest.mark.parametrize("direction", ["max", "min"])
def test_the_gate_numbers_hold_the_group_count_only_with_groups(direction):
    p, c, groups = _real()
    if direction == "min":
        p, c = c, p
    g = lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction=direction, repeats=3,
                            groups=groups, dev_groups=8)
    nf = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction=direction, repeats=3,
                        groups=groups, dev_groups=8)
    assert g.numbers["groups"] == 8 and g.numbers["bar"] == nf.bar and g.numbers["se_items"] == nf.se_items
    assert g.numbers["dev_groups_eff"] == nf.dev_groups_eff == 8.0
    assert g.numbers["items"] == 103 and g.passed is (nf.improvement > nf.bar)
    plain = lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction=direction, repeats=3)
    assert "groups" not in plain.numbers and "dev_groups_eff" not in plain.numbers
    sized = lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction=direction, repeats=3,
                                groups=groups, dev_group_sizes=[70] + [6] * 7)
    assert sized.numbers["dev_groups_eff"] == pytest.approx(112 ** 2 / (70 ** 2 + 7 * 36), rel=1e-12)


def test_the_grouped_bar_can_turn_a_naive_pass_into_within_noise():
    # bugs that rise and fall with their module: counted one by one the gain looks sure, by module it is not
    p, c, groups = grouped(REAL_SIZES, [0.6, 0.4, -0.2, 0.3, -0.1, 0.5, 0.0, 0.1],
                           noise=lambda g, j: (j % 3 - 1) * 0.02)
    naive = lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", repeats=3)
    honest = lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction="max", repeats=3,
                                 groups=groups, dev_groups=8)
    assert naive.passed and not honest.passed and honest.reason.endswith("within noise ({:.3f})".format(
        honest.numbers["bar"]))
    assert honest.numbers["improvement"] == naive.numbers["improvement"]


# --- (6) part 1's real shape ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_the_real_shape_grouped_bar_against_the_per_module_bar(direction, repeats):
    """8 unseen modules of uneven size (12 + 7 × 13 = 103 bugs), every bug of a module scoring alike. The grouped bar
    weighs a module by its bugs and the per-module bar weighs modules equally, so they are not equal in general; the
    grouped SE is never below min_g(G · n_g / N) = 96/103 of the per-module one (Σ w_g² e_g² ≥ w_min² Σ e_g², and the
    weighted mean's spread is at least the plain mean's), and the bars inherit that bound. With every module the same
    size the two are equal to float error (`test_identical_items_in_equal_groups_give_the_per_group_numbers`)."""
    rng = random.Random(5201 + repeats)
    sign = 1 if direction == "max" else -1
    floor = 8 * min(REAL_SIZES) / 103
    ratios = []
    for _ in range(300):
        gains = [sign * rng.gauss(0.15, 0.2) for _ in range(8)]
        p, c, groups = grouped(REAL_SIZES, gains)
        mp, mc_ = per_module(gains)
        bug = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=1e-6, direction=direction,
                             repeats=repeats, groups=groups, dev_group_sizes=[14] * 8)
        module = lg.noise_floor(mp, mc_, SIGMA_RUN_RERUNS, dev_items=8, margin=1e-6, direction=direction,
                                repeats=repeats)
        # the run term: 8 equal check modules over the unseen G_eff 7.995 is under the item ratio 112/103 (R2's floor)
        assert bug.sigma_scaled == pytest.approx(module.sigma_scaled * math.sqrt(112 / 103), rel=1e-12)
        assert bug.se_items >= floor * module.se_items - 1e-12 and bug.bar >= floor * module.bar - 1e-12
        ratios.append(bug.bar / module.bar)
    assert 0.97 < statistics.fmean(ratios) < 1.03  # near-equal sizes: on average the two bars agree within 3 %
    # the bound is nearly tight: only the smallest module moves, so the grouped SE is below the per-module one
    p, c, groups = grouped(REAL_SIZES, [sign * 1.0] + [0.0] * 7)
    mp, mc_ = per_module([sign * 1.0] + [0.0] * 7)
    bug = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=1e-6, direction=direction, repeats=repeats,
                         groups=groups, dev_group_sizes=[14] * 8)
    module = lg.noise_floor(mp, mc_, SIGMA_RUN_RERUNS, dev_items=8, margin=1e-6, direction=direction, repeats=repeats)
    assert floor * module.se_items - 1e-12 <= bug.se_items < 0.95 * module.se_items


def test_the_real_shape_worked_example():
    """The report's worked example: per-module items, per-bug items as coded today (naive), per-bug grouped."""
    gains = [0.45, 0.02, 0.38, -0.15, 0.50, 0.10, 0.30, 0.02]  # spread like D0's version 5 (gain 0.20, bar 0.22)
    p, c, groups = grouped(REAL_SIZES, gains, noise=lambda g, j: ((g * 5 + j * 7) % 9 - 4) * 0.025)
    mp, mc_ = per_module([statistics.fmean(c[k] - p[k] for k in groups if groups[k] == f"mod{g}")
                          for g in range(8)])
    kw = dict(margin=0.05, direction="max", repeats=1)
    module = lg.noise_floor(mp, mc_, SIGMA_RUN_RERUNS, dev_items=8, **kw)
    naive = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, **kw)
    honest = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, groups=groups, dev_group_sizes=[14] * 8, **kw)
    assert naive.bar < 0.8 * module.bar  # the naive per-bug bar is too low, as part 1 found (17-25 %)
    assert abs(honest.bar - module.bar) < 0.03 * module.bar
    assert honest.sigma_scaled == pytest.approx(module.sigma_scaled * math.sqrt(112 / 103), rel=1e-12)  # R2 floor
    assert honest.groups == 8 and naive.groups is None


# --- (4) the grouped paired gate ------------------------------------------------------------------------------------------
PK = dict(noise_floor_passed=True, noun="bug", noun_plural="bugs")


@pytest.mark.parametrize("direction", ["max", "min"])
def test_a_group_heavy_candidate_cannot_pass_though_the_item_count_would(direction):
    # one big module improves a lot, the seven others all get a little worse
    sign = 1 if direction == "max" else -1
    p, c, groups = grouped([40] + [3] * 7, [sign * 0.5] + [sign * -0.05] * 7)
    items = lg.gate_paired(p, c, direction=direction, **PK)
    assert items.passed and items.numbers["better"] == 40 and items.numbers["worse"] == 21
    by_group = lg.gate_paired(p, c, direction=direction, groups=groups, **PK)
    assert not by_group.passed
    assert by_group.reason.startswith("Not better on enough groups: 1 of 8 changed ones (chance alone")
    assert dict(by_group.numbers) == {"mean_diff": by_group.numbers["mean_diff"], "better": 1, "worse": 7, "ties": 0,
                                      "changed": 8, "items": 61, "groups": 8,
                                      "p": pytest.approx(lg.sign_test_p(1, 8))}
    assert by_group.numbers["mean_diff"] == items.numbers["mean_diff"] > 0  # (1) stays the mean over items


@pytest.mark.parametrize("direction", ["max", "min"])
def test_seven_of_eight_better_groups_pass_and_six_do_not(direction):
    sign = 1 if direction == "max" else -1
    wobble = lambda g, j: sign * ((j % 4) - 1.5) * 0.04  # items within a module move both ways
    p, c, groups = grouped(REAL_SIZES, [sign * 0.1] * 7 + [sign * -0.05], noise=wobble)
    g = lg.gate_paired(p, c, direction=direction, groups=groups, **PK)
    assert g.passed and g.reason == ("Better on 7 of 8 changed groups (chance alone would do this 3.5% of the time; "
                                     "5% or less needed)")
    assert g.numbers["groups"] == 8 and g.numbers["items"] == 103 and g.numbers["p"] == lg.sign_test_p(7, 8)
    p, c, groups = grouped(REAL_SIZES, [sign * 0.12] * 6 + [sign * -0.05] * 2, noise=wobble)
    g = lg.gate_paired(p, c, direction=direction, groups=groups, **PK)
    assert not g.passed and g.reason.startswith("Not better on enough groups: 6 of 8 changed ones")


def test_a_group_whose_mean_is_float_error_is_a_tie():
    p, c, groups = grouped([2] * 6, [0.2] * 5 + [0.0])
    p["mod5/bug00"], c["mod5/bug00"] = 0.3, 0.4  # +0.10000000000000003
    p["mod5/bug01"], c["mod5/bug01"] = 0.7, 0.6  # -0.09999999999999998: the group's mean is about 2.8e-17
    g = lg.gate_paired(p, c, direction="max", groups=groups, **PK)
    assert g.numbers["ties"] == 1 and g.numbers["changed"] == 5 and g.numbers["better"] == 5 and g.passed


def test_too_few_changed_groups_fail_as_too_few_in_group_words():
    p, c, groups = grouped([5] * 6, [0.2, 0.3, 0.1, 0.2, 0.0, 0.0])
    g = lg.gate_paired(p, c, direction="max", groups=groups, **PK)
    assert not g.passed and g.reason == ("Only 4 groups changed between versions; at least 5 must change to tell it "
                                         "from luck")
    assert g.numbers["changed"] == 4 and g.numbers["ties"] == 2 and g.numbers["groups"] == 6


def test_all_tied_groups_and_the_mean_reasons_keep_their_words():
    p, c, groups = grouped([3] * 5, [0.0] * 5)
    g = lg.gate_paired(p, c, direction="max", groups=groups, **PK)
    assert g.reason == "All ties: no group scored differently"
    p, c, groups = grouped([3] * 6, [-0.1] * 6)
    g = lg.gate_paired(p, c, direction="max", groups=groups, **PK)
    assert g.reason == "Not better on average (-0.100 per bug)"  # the mean is per item, so the item noun stays
    p, c, groups = grouped([3] * 6, [0.1] * 6)
    g = lg.gate_paired(p, c, direction="max", groups=groups, noise_floor_passed=False, noun="bug", noun_plural="bugs")
    assert g.reason == "Better on average (+0.100 per bug), but within the noise"


@pytest.mark.parametrize("name", list("ABCD"))
@pytest.mark.parametrize("direction", ["max", "min"])
def test_groups_of_one_item_count_like_items_in_the_paired_gate(name, direction):
    p, c, *_ = cases()[name]
    today = lg.gate_paired(p, c, direction=direction, noun="day", noun_plural="days", noise_floor_passed=True)
    ones = lg.gate_paired(p, c, direction=direction, noun="day", noun_plural="days", noise_floor_passed=True,
                          groups={k: f"g-{k}" for k in p})
    assert ones.passed == today.passed
    assert {k: v for k, v in ones.numbers.items() if k != "groups"} == dict(today.numbers)
    assert ones.numbers["groups"] == len(p)
    assert ones.reason.replace("groups", "days").replace("group", "day") == today.reason


# --- labels never leave the gates ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_a_canary_label_never_appears_in_any_result(direction, repeats):
    p, c, groups = _real()
    groups = {k: (CANARY if v == "mod0" else CANARY + v) for k, v in groups.items()}
    nf = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction=direction, repeats=repeats,
                        groups=groups, dev_groups=8)
    results = [nf]
    for passed in (True, False):
        results.append(lg.gate_paired(p, c, noise_floor_passed=passed, direction=direction, noun="bug",
                                      noun_plural="bugs", groups=groups))
    results.append(lg.gate_noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.05, direction=direction,
                                       repeats=repeats, groups=groups, dev_groups=8))
    for result in results:
        assert CANARY not in repr(result)
        if isinstance(result, lg.GateResult):
            assert all(type(v) in (int, float) for v in result.numbers.values())
            assert all(CANARY not in k for k in result.numbers)
    assert all(type(v) in (int, float) for v in dataclasses.astuple(nf))


# --- (5) the smallest visible gain --------------------------------------------------------------------------------------
@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_the_smallest_visible_gain_agrees_with_the_grouped_gate(repeats):
    # every bug gains the same: no item spread, so the gate's bar is exactly its run part
    p, c, groups = grouped(REAL_SIZES, [0.1] * 8)
    sd = statistics.stdev(SIGMA_RUN_RERUNS)
    for check in ({"dev_groups": 8}, {"dev_group_sizes": [14] * 8}, {"dev_group_sizes": [70] + [6] * 7}):
        nf = lg.noise_floor(p, c, SIGMA_RUN_RERUNS, dev_items=112, margin=0.01, direction="max", repeats=repeats,
                            groups=groups, **check)
        sv = lg.smallest_visible_gain(SIGMA_RUN_RERUNS, dev_items=112, unseen_items=103, margin=0.01, repeats=repeats,
                                      unseen_group_sizes=REAL_SIZES, **check)
        assert nf.se_items == pytest.approx(0, abs=1e-15) and sv == pytest.approx(nf.bar, rel=1e-12)
    plain = lg.smallest_visible_gain(SIGMA_RUN_RERUNS, dev_items=112, unseen_items=103, margin=0.01, repeats=repeats)
    assert plain == pytest.approx(2 * math.sqrt(2) * sd * math.sqrt(112 / 103) / math.sqrt(repeats), rel=1e-12)
    for counts in ({"dev_groups": 8, "unseen_groups": 8}, {"dev_group_sizes": [14] * 8, "unseen_group_sizes": REAL_SIZES},
                   {"dev_groups": 4, "unseen_groups": 16}, {"dev_group_sizes": [70] + [6] * 7, "unseen_groups": 8}):
        # the group ratio is under the item ratio: the item ratio is the floor (R2)
        assert lg.smallest_visible_gain(SIGMA_RUN_RERUNS, dev_items=112, unseen_items=103, margin=0.01,
                                        repeats=repeats, **counts) == pytest.approx(plain, rel=1e-12)
    wide = lg.smallest_visible_gain(SIGMA_RUN_RERUNS, dev_items=112, unseen_items=103, margin=0.01, repeats=repeats,
                                    dev_groups=16, unseen_group_sizes=REAL_SIZES)  # the group ratio 16/7.995 is larger
    assert wide == pytest.approx(2 * math.sqrt(2) * sd * math.sqrt(16 / REAL_G_EFF) / math.sqrt(repeats), rel=1e-12)
    assert wide > plain


def test_the_smallest_visible_gain_keeps_the_margin_floor_with_groups():
    sv = lg.smallest_visible_gain([0.5, 0.5001], dev_items=112, unseen_items=103, margin=0.2, dev_groups=8,
                                  unseen_groups=8)
    assert sv == 0.2


# --- the step's planted bugs ----------------------------------------------------------------------------------------------
def test_the_d0b2_planted_bugs_are_all_on_the_gates_and_apply_exactly_once():
    spec = importlib.util.spec_from_file_location("mutation_check_d0b2", ROOT / "tools" / "mutation_check.py")
    mc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mc)
    mine = [m for m in mc.MUTANTS if m[3].startswith("d0b2:")]
    assert len(mine) == 46 and len({m[3] for m in mine}) == 46
    assert {m[0] for m in mine} == {"core/agents/loop_gates.py"} and not set(m[3] for m in mine) & set(mc.EQUIVALENT)
    assert mc.check_mutants(mine, ROOT) == ([], [])


# --- fix round R1 and R2: grouping never lowers the bar -------------------------------------------------------------------
def _ungrouped_and_grouped(p, c, groups, reruns, dev_items, check, repeats=1, direction="max", margin=1e-6):
    kw = dict(dev_items=dev_items, margin=margin, direction=direction, repeats=repeats)
    return (lg.noise_floor(p, c, reruns, **kw), lg.noise_floor(p, c, reruns, groups=groups, **kw, **check),
            lg.gate_noise_floor(p, c, reruns, **kw), lg.gate_noise_floor(p, c, reruns, groups=groups, **kw, **check))


def test_r1_equal_group_means_with_wide_spread_inside_do_not_shrink_the_item_part():
    """The reviewer's case: 5 groups of 2 items, each +1.1 and -0.9 (every group's mean +0.1). CR1 alone would see no
    spread at all (SE 0) and let the gain through; with the sample-SE floor the grouped bar is the ungrouped one."""
    p, c, groups = grouped([2] * 5, [0.1] * 5, base=0.0, noise=lambda g, j: 1.0 if j == 0 else -1.0)
    plain, bars, plain_gate, gate = _ungrouped_and_grouped(p, c, groups, [0.5, 0.52, 0.48], 10, {"dev_groups": 5},
                                                           margin=0.01)
    assert lg._cluster_se([c[k] - p[k] for k in sorted(p)], [groups[k] for k in sorted(p)]) < 1e-12  # CR1 alone: 0
    assert bars.se_items == plain.se_items and bars.bar >= plain.bar
    assert not plain_gate.passed and not gate.passed and plain.improvement == pytest.approx(0.1)


def test_r2_a_lopsided_check_side_does_not_shrink_the_run_part():
    """The reviewer's case: check sizes [100, 2, 2, 2, 2, 2] (G_eff 1.21) against 104 unseen items in 8 groups. The
    group ratio 1.21/8 alone would scale the run noise down about 2.6 times; the item ratio 110/104 is the floor."""
    p, c, groups = grouped([13] * 8, [0.05, 0.06, 0.04, 0.05, 0.07, 0.03, 0.05, 0.06])
    check = [100, 2, 2, 2, 2, 2]
    plain, bars, _, _ = _ungrouped_and_grouped(p, c, groups, SIGMA_RUN_RERUNS, 110, {"dev_group_sizes": check})
    assert g_eff(check) == pytest.approx(1.2076, abs=1e-4)
    assert bars.sigma_scaled == pytest.approx(plain.sigma_scaled, rel=1e-12) and bars.bar >= plain.bar
    assert bars.dev_groups_eff == pytest.approx(g_eff(check))
    sv = lg.smallest_visible_gain(SIGMA_RUN_RERUNS, dev_items=110, unseen_items=104, margin=1e-6,
                                  dev_group_sizes=check, unseen_groups=8)
    assert sv == lg.smallest_visible_gain(SIGMA_RUN_RERUNS, dev_items=110, unseen_items=104, margin=1e-6)


@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_grouping_never_lowers_the_bar_below_the_ungrouped_one(direction, repeats):
    """Seeded draws of everything that moves the two parts: group count and sizes on both sides, group effects, the
    spread inside groups, and the run noise. The grouped bar (and its SE and run term) is never below the ungrouped."""
    rng = random.Random(7700 + repeats + (0 if direction == "max" else 50))
    for _ in range(250):
        sizes = [rng.randint(1, 15) for _ in range(rng.randint(5, 10))]
        effects = [rng.gauss(0.1, rng.choice([0.0, 0.05, 0.3])) for _ in sizes]
        inside = rng.choice([0.0, 0.02, 0.5])
        p, c, groups = grouped(sizes, effects, noise=lambda g, j: rng.gauss(0, inside))
        check = [rng.randint(1, 20) for _ in range(rng.randint(1, 10))]
        reruns = [rng.uniform(0.4, 0.8) for _ in range(rng.randint(2, 4))]
        extra = rng.choice([{"dev_group_sizes": check}, {"dev_groups": len(check)}])
        plain, bars, plain_gate, gate = _ungrouped_and_grouped(p, c, groups, reruns, sum(check), extra,
                                                               repeats=repeats, direction=direction, margin=0.01)
        assert bars.se_items >= plain.se_items and bars.sigma_scaled >= plain.sigma_scaled
        assert bars.bar >= plain.bar and (plain_gate.passed or not gate.passed)

