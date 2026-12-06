"""Planted bugs of 5.2 DF-B (the watcher's first look after a restart; resume safety and atomic saves of
tools/mutation_check.py). Prefix "dfb:". Run only against tests/test_run_watch_rw.py
tests/test_mutation_resume_rs.py tests/test_mutation_early_stop_sx.py."""

RW, MC = "tools/run_watch.py", "tools/mutation_check.py"

MUTANTS = [
    # edge case 2: a dead writer's young file from before the watch is said once, on the first look only
    (RW, "            if not first_look:\n                return None",
     "            if False:\n                return None", "dfb: watch: an old dead file is said on every look, not the first only"),
    (RW, "            if not first_look:\n                return None",
     "            if True:\n                return None", "dfb: watch: an old dead file is never said, not even on the first look"),
    (RW, "stopped before this watch began: its process is gone", "stopped without finishing: its process is gone",
     "dfb: watch: the first-look line does not say it was before the watch"),
    (RW, "since, first_look) for r in runs", "since) for r in runs",
     "dfb: watch: the first look is not passed to the check"),
    (RW, "        found = check(runs, clock(), alive, 60 * stall_min, deadline, since, first)",
     "        found = check(runs, clock(), alive, 60 * stall_min, deadline, since, False)",
     "dfb: watch: the first look is never marked first"),
    # edge case 3: no --save onto a --resume file that holds results outside this run's part; atomic saves
    (MC, "    if not save:\n        return None\n    target = Path(save).resolve()",
     "    if False:\n        return None\n    target = Path(save).resolve()", "dfb: resume: a run with no --save is checked too"),
    (MC, "        if Path(path).resolve() != target:\n            continue",
     "        if str(path) != save:\n            continue", "dfb: resume: the same file named another way is not noticed"),
    (MC, "        if Path(path).resolve() != target:\n            continue",
     "        if False:\n            continue", "dfb: resume: a save to a new file is refused too"),
    (MC, "if r[\"outcome\"] in CARRIED and r[\"label\"] in known and r[\"label\"] not in kept}",
     "if r[\"outcome\"] in CARRIED and r[\"label\"] in known}",
     "dfb: resume: what the run keeps is counted as lost (the usual restart is refused)"),
    (MC, "if r[\"outcome\"] in CARRIED and r[\"label\"] in known and r[\"label\"] not in kept}",
     "if r[\"label\"] in known and r[\"label\"] not in kept}",
     "dfb: resume: results that are not final count as lost"),
    (MC, "if r[\"outcome\"] in CARRIED and r[\"label\"] in known and r[\"label\"] not in kept}",
     "if r[\"outcome\"] in CARRIED and r[\"label\"] in known and r[\"label\"] in kept}",
     "dfb: resume: what is lost is what the run keeps"),
    (MC, "    if not lost:\n        return None\n    return (f\"--save names",
     "    if False:\n        return None\n    return (f\"--save names", "dfb: resume: the refusal is given even when nothing would be lost"),
    (MC, "    if args.resume and args.save and not args.list:  # 5.2 DF: before anything runs",
     "    if False:  # 5.2 DF: before anything runs", "dfb: resume: the refusal is never asked for"),
    (MC, "save_onto_resume(args.save, args.resume, {m[3] for m in carried_list} | {m[3] for m in mutants})",
     "save_onto_resume(args.save, args.resume, {m[3] for m in mutants})",
     "dfb: resume: the carried ones are not counted as kept"),
    (MC, "        write_json_atomic(Path(save), results)  # 5.2 DF: whole or not at all, as every other save",
     "        Path(save).write_text(json.dumps(results, indent=1), encoding=\"utf-8\")",
     "dfb: merge: the merged save is written in place"),
    (MC, "            write_json_atomic(Path(args.save), results)  # 5.2 DF: a stop (or a crash) never leaves half a file",
     "            Path(args.save).write_text(json.dumps(results, indent=1), encoding=\"utf-8\")",
     "dfb: early stop: the stop's save is written in place"),
]
