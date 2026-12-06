"""Planted bugs of 5.3 FX1 (docs/briefs/s5-3-fx1.md: per-machine resume, the one safe save, the loop state line). Prefix
"s53fx1:" (not "fx1:": 5.2 FX1 already used that prefix, and --prefix matches by start). Run only against
tests/test_mutation_resume_rs.py tests/test_atomic_write.py tests/test_s5_3_fx1.py tests/test_agents_hooks_installer.py. (Item 3 is a test-speed change; item 5 is UI only: no planted bugs, per the
frontend plan.) Some older planted bugs were re-anchored onto core/atomic_write.py with their own labels (rs:, rw:,
tp:, a5:); those are not repeated here."""

MC, AW, RP, AH, DS = ("tools/mutation_check.py", "core/atomic_write.py", "tools/run_progress.py", "tools/agents_hooks.py",
                      "tools/demo_server.py")
W, API, DL = "core/agents/loop_wiring.py", "core/agents/api.py", "tools/demo_loops.py"

MUTANTS = [
    # 1. per-machine resume: the shard split is over the whole selection, before the carried ones are taken out
    (MC, ("        mutants = shard_mutants(mutants, shard_i, shard_n)\n    carried_list",
          "    mutants = [m for m in mutants if m[3] not in carried]\n    if args.shard:  # on stderr"),
     ("        pass\n    carried_list",
      "    mutants = [m for m in mutants if m[3] not in carried]\n    if args.shard:\n"
      "        mutants = shard_mutants(mutants, shard_i, shard_n)\n"
      "        carried_list = shard_mutants(carried_list, shard_i, shard_n)\n    if args.shard:  # on stderr"),
     "s53fx1: resume: the shard split is over what is left (a lone resume overlaps the other shards)"),
    (MC, "        mutants = shard_mutants(mutants, shard_i, shard_n)\n    carried_list",
     "        mutants = shard_mutants(mutants, shard_i, shard_n)[1:]\n    carried_list",
     "s53fx1: resume: a shard drops one of its own planted bugs"),
    # 2. the one safe save
    (AW, "        except PermissionError:  # a Windows sharing error", "        except OSError:  # a Windows sharing error",
     "s53fx1: save: any error is tried again, not only a sharing error"),
    (AW, "            os.fsync(handle.fileno())\n", "", "s53fx1: save: the data is not fsynced before the replace"),
    (AW, "        if harden is not None:\n            harden(temp)", "        if False:\n            harden(temp)",
     "s53fx1: save: harden is never run"),
    (AW, "os.O_CREAT | os.O_EXCL | os.O_WRONLY", "os.O_CREAT | os.O_TRUNC | os.O_WRONLY",
     "s53fx1: save: a private temp file is not created exclusively"),
    (AW, "        temp.unlink(missing_ok=True)\n        fd = os.open", "        fd = os.open",
     "s53fx1: save: a stale private temp file blocks the save"),
    (AW, "    if make_dirs:\n        path.parent.mkdir", "    if False:\n        path.parent.mkdir",
     "s53fx1: save: make_dirs makes no folder"),
    (AW, 'f".{os.getpid()}.tmp"', '".tmp"', "s53fx1: save: the temp file is not named for this process"),
    (AW, "            now = path.read_bytes() if path.exists() else None",
     "            now = path.read_bytes() if path.exists() else expect", "s53fx1: save: a file gone since it was read is no change"),
    (AW, "ensure_ascii=ensure_ascii) + newline", "ensure_ascii=ensure_ascii)", "s53fx1: save: the JSON's last newline is left out"),
    (AW, '    if line_end != "\\n":', "    if False:", "s53fx1: save: the line ends are always LF"),
    (MC, "        Path(path), value, indent=indent, separators=None if indent else (\",\", \":\"), line_end=os.linesep,",
     "        Path(path), value, indent=indent, separators=None if indent else (\",\", \":\"),",
     "s53fx1: mutants: the save's line ends change from the old text-mode write"),
    (RP, "                                     tries=1, make_dirs=True)", "                                     make_dirs=True)",
     "s53fx1: progress: a refused write is tried three times inside a writer that retries or warns"),
    (RP, "        module = sys.modules.setdefault(name, module)", "        pass",
     "s53fx1: progress: the helper is loaded again on every write"),
    (AH, "    except atomic_write.Changed:", "    except ValueError:",
     "s53fx1: installer: a concurrent change is a crash, not the plain refusal"),
    # (the 5.3 FX1 review: a copy without the helper is refused up front; the helper is kept per source path)
    (MC, "    if (args.save or args.map_cache) and not (args.list or args.check):", "    if False:",
     "s53fx1: mutants: a tool copy without the helper starts a save run anyway"),
    (MC, "    if (args.save or args.map_cache) and not (args.list or args.check):",
     "    if args.save or args.map_cache:", "s53fx1: mutants: --list with --save needs the helper too"),
    (RP, '    name = f"{ATOMIC_MODULE}_{hashlib.sha256(str(source).encode()).hexdigest()[:12]}"',
     "    name = ATOMIC_MODULE", "s53fx1: progress: one helper per process, whichever copy loaded first"),
    # (the 5.3 FX1 review: the installer's own choices on the save)
    (AH, "private=True, temp_suffix=\".mc-tmp\"", "private=False, temp_suffix=\".mc-tmp\"",
     "s53fx1: installer: the temp file is not created private and exclusive"),
    (AH, "harden=winsec.harden_file if harden else None,", "harden=None,",
     "s53fx1: installer: the forwarder's temp file is never hardened"),
    (AH, "harden=winsec.harden_file if harden else None,", "harden=winsec.harden_file,",
     "s53fx1: installer: every temp file is hardened, the user's settings too"),
    (AH, "private=True, temp_suffix=\".mc-tmp\", tries=1)", "private=True, tries=1)",
     "s53fx1: installer: the temp file loses its .mc-tmp name"),
    (DS, '    atomic_write.write_bytes(path, text.replace("\\n", os.linesep).encode("utf-8"), temp_suffix=".tmp")',
     '    atomic_write.write_bytes(path, text.encode("utf-8"), temp_suffix=".tmp")',
     "s53fx1: demo: the deadlines file's line ends change from the old text-mode write"),
    # 4. the loop state line
    (W, '        note = STATE_UNREADABLE_LINE if getattr(self.l, "state_unreadable", False) else None',
     "        note = None", "s53fx1: loops: the list never says the state can't be read"),
    (W, '        note = STATE_UNREADABLE_LINE if getattr(self.l, "state_unreadable", False) else None',
     "        note = STATE_UNREADABLE_LINE", "s53fx1: loops: the list always says the state can't be read"),
    (W, 'STATE_UNREADABLE = STATE_UNREADABLE_LINE + " Nothing was started."', "STATE_UNREADABLE = STATE_UNREADABLE_LINE",
     "s53fx1: loops: the refusal drops its last sentence"),
    (API, "(not isinstance(note, str) or not note or len(note) > LOOP_STATE_NOTE_MAX)",
     "(not isinstance(note, str) or len(note) > LOOP_STATE_NOTE_MAX)", "s53fx1: route: an empty state note is relayed"),
    (API, "(not isinstance(note, str) or not note or len(note) > LOOP_STATE_NOTE_MAX)",
     "(not isinstance(note, str) or not note)", "s53fx1: route: a state note of any length is relayed"),
    (API, "(not isinstance(note, str) or not note or len(note) > LOOP_STATE_NOTE_MAX)",
     "(not note or len(note) > LOOP_STATE_NOTE_MAX)", "s53fx1: route: a state note that is not text is relayed"),
    (API, '            return 200, {"loops": clean, "state_note": note}', '            return 200, {"loops": clean, "state_note": None}',
     "s53fx1: route: the state note is not relayed"),
    (DL, '                    "state_note": STATE_UNREADABLE_LINE if self.state_unreadable else None}',
     '                    "state_note": None}', "s53fx1: demo: the switch never shows the state line"),
    (DL, "            self.state_unreadable = False\n", "", "s53fx1: demo: a reset keeps the state line"),
]
