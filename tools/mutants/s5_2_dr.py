"""5.2 DR planted bugs (docs/briefs/s5-2-dr-default-repeats.md): a loop's own default repeats. Prefix "dr:".
Run only against tests/test_loop_default_repeats_dr.py tests/test_loops_rg.py (use --timeout 900). Python only: the
dialog's start is covered by Vitest."""

LOOPS = "core/agents/loops.py"
WIRING = "core/agents/loop_wiring.py"

MUTANTS = [
    # the schema: the range ends, absent, the value kept, whole numbers only
    (LOOPS, "    if not _is_int(default_repeats, 1, REPEATS_LIMIT):", "    if not _is_int(default_repeats, 0, REPEATS_LIMIT):",
     "dr: schema: 0 is accepted"),
    (LOOPS, "    if not _is_int(default_repeats, 1, REPEATS_LIMIT):", "    if not _is_int(default_repeats, 1, REPEATS_LIMIT + 1):",
     "dr: schema: 4 is accepted"),
    (LOOPS, '    default_repeats = doc.get("default_repeats", 1)', '    default_repeats = doc.get("default_repeats", 2)',
     "dr: schema: absent means 2"),
    (LOOPS, ', default_repeats)\n\n\ndef shadow_manifest_days', ', 1)\n\n\ndef shadow_manifest_days',
     "dr: schema: the value is dropped"),
    (LOOPS, "    if not _is_int(default_repeats, 1, REPEATS_LIMIT):",
     "    if not (isinstance(default_repeats, int) and 1 <= default_repeats <= REPEATS_LIMIT):",
     "dr: schema: true is accepted"),
    (LOOPS, "    if not _is_int(default_repeats, 1, REPEATS_LIMIT):",
     "    if not (isinstance(default_repeats, (int, float)) and 1 <= default_repeats <= REPEATS_LIMIT):",
     "dr: schema: a float is accepted"),
    # the launch: absent means the loop's default; a request's own wins and is still range-checked
    (WIRING, '        repeats = body.get("repeats", spec.default_repeats)  # 5.2 DR: a request\'s own repeats win, else the loop\'s default',
     '        repeats = body.get("repeats", 1)  # 5.2 DR: a request\'s own repeats win, else the loop\'s default',
     "dr: launch: a request without repeats takes 1"),
    (WIRING, '        repeats = body.get("repeats", spec.default_repeats)  # 5.2 DR: a request\'s own repeats win, else the loop\'s default',
     '        repeats = spec.default_repeats  # 5.2 DR: a request\'s own repeats win, else the loop\'s default',
     "dr: launch: the loop's default beats a request's repeats"),
    (WIRING, '        if "repeats" in body and not _num_ok(body["repeats"], 1, loop_gates.MAX_REPEATS, int):',
     '        if False and not _num_ok(body["repeats"], 1, loop_gates.MAX_REPEATS, int):',
     "dr: launch: a request's repeats are not range-checked"),
    # what the dialog is told
    (WIRING, '                             "repeats": spec.default_repeats},  # 5.2 DR: the loop\'s own default',
     '                             "repeats": 1},  # 5.2 DR: the loop\'s own default', "dr: pin: the dialog starts at 1"),
    (WIRING, '"cap": cap, "repeats": spec.default_repeats,  # 5.2 DR', '"cap": cap, "repeats": 1,  # 5.2 DR',
     "dr: pin: the room line counts 1 repeat"),
    (WIRING, '                          "default_repeats": spec.default_repeats if spec is not None else 1})  # 5.2 DR',
     '                          "default_repeats": 1})  # 5.2 DR', "dr: options: the repo's default is always 1"),
    (WIRING, '                          "default_repeats": spec.default_repeats if spec is not None else 1})  # 5.2 DR',
     '                          "default_repeats": spec.default_repeats if spec is not None else 2})  # 5.2 DR',
     "dr: options: a repo with no readable loop says 2"),
]
