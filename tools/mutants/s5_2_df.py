"""5.2 DF-A planted bugs (docs/briefs/s5-2-df-d9-fixes.md, "DF-A"): the record's floor under the unseen-look count, the
unreadable-state refusal, the trimmed save, the salt carry, the second-path line and the plain words.
Tests: tests/test_s5_2_df_a.py (the wiring cases are slow: use a timeout of about 1500 s)."""

L, W, LA, S, H = ("core/agents/lineage.py", "core/agents/loop_wiring.py", "core/agents/launcher.py",
                  "core/agents/store.py", "core/agents/hello_gate.py")
C, G, R, SA = "core/agents/collector.py", "core/agents/loop_gates.py", "core/agents/loop_runner.py", "core/agents/salt.py"

MUTANTS = [
    # the record's count (lineage)
    (L, '        pin, looks = data["appearance"].get("pin_hash"), data["appearance"].get("unseen_looks")', '        pin, looks = data["appearance"].get("pin_hash"), None', 'dfa: record: a version\'s unseen looks count nothing'),
    (L, '        pin = store.looks_pins.get((data["run_id"], data["number"]))', '        pin = None', 'dfa: record: a state change\'s unseen looks count nothing'),
    (L, '        looks = store.pin_looks.get(pin, 0) + int(data["numbers"]["looks"])', '        looks = store.pin_looks.get(pin, 0)', 'dfa: record: an ended unseen A/B adds nothing'),
    (L, '    elif etype == "ab" and data["action"] != "ab_started" and data["split"] == "holdout":', '    elif etype == "ab" and data["action"] != "ab_started":', 'dfa: record: a check-items A/B counts as unseen looks'),
    (L, '    elif etype == "ab" and data["action"] != "ab_started" and data["split"] == "holdout":', '    elif etype == "ab" and data["split"] == "holdout":', 'dfa: record: an A/B start counts too'),
    (L, '    if store.looks_skip > 0:\n        store.looks_skip -= 1\n        return', '    if False:\n        return', 'dfa: compact: the kept lines count again after an archive header'),
    (L, '        header["pin_looks"] = dict(store.pin_looks)', '        header["pin_looks"] = {}', 'dfa: compact: the archived versions\' looks are lost'),
    (L, '                or ("pin_looks" in data) != ("looks_lines" in data) or not _pin_looks_ok(data.get("pin_looks", {})) \\', '                or not _pin_looks_ok(data.get("pin_looks", {})) \\', 'dfa: header: half a count is accepted'),
    (L, '    store.pin_looks[pin] = min(loop_runner.MAX_LOOKS, max(store.pin_looks.get(pin, 0), looks))', '    store.pin_looks[pin] = min(loop_runner.MAX_LOOKS, looks)', 'dfa: record: an older smaller count lowers it'),
    (L, '        line = f"{head}: results are starting to fit them. A fresh set of unseen {noun_plural} is needed."', '        line = f"{head}: they are worn. Ask for a fresh set"', 'dfa: words: the worn line says ask for a fresh set'),
    # the wiring's floor and aliases
    (W, '        return min(lr.MAX_LOOKS, max([int(record), *totals.values(), *started]))', '        return min(lr.MAX_LOOKS, max([*totals.values(), *started]))', 'dfa: floor: the record is not read'),
    (W, '            return [repo_id, *[i for i in self.aliases.get(repo_id, ()) if i != repo_id]]', '            return [repo_id]', 'dfa: aliases: a carried id counts alone'),
    (W, '    return lr.MAX_LOOKS if split == "holdout" else 0', '    return 0', 'dfa: load: an unreadable unseen count reads as 0'),
    (W, '        return max(0, min(lr.MAX_LOOKS, math.ceil(value) if split == "holdout" else int(value)))', '        return min(lr.MAX_LOOKS, math.ceil(value) if split == "holdout" else int(value))', 'dfa: load: a negative count is kept'),
    # re-anchored from older steps whose text DF-A moved (d6 / fx1 / c9fix: their old lines no longer apply)
    (W, '            totals[r.meta["repo_id"]] += own\n            started.append(int((r.runner.s["run"].get("prior_looks") or {}).get("holdout", 0)) + own)', '            pass', "dfa: floor: a live run's own looks are left out (was d6)"),
    (W, '                                                                         record=record))  # (DF-A: read before _mu)', '                                                                         record=0)) if False else prior["holdout"]', "dfa: launch: a stopped run's looks are not counted at the commit (was fx1)"),
    (L, '    if state == "warn":\n        line = f"{head}: results are starting to fit them."', '    if False:\n        line = f"{head}: results are starting to fit them."', 'dfa: words: no warn line (was d6)'),
    (W, '        prunable = [r for r in runs if r.meta.get("run_ended")\n', '        prunable = [r for r in runs if True\n', 'dfa: prune: a run whose end is not handled is pruned (was fx1)'),
    (W, '        remove_folder_in(self.l.folder / LOOPS_DIR, run.run_id)  # S-1: its notes and leftovers go too', '        pass', 'dfa: prune: a pruned run keeps its folder (was c9fix S-1)'),
    # review fixes: the leftover A/B's worst case, damaged counts said as damage
    (W, '                    numbers.update(looks=2 * loop_gates.AB_REPEATS)', '                    pass', 'dfa: leftover: an unseen A/B with no kept progress records 0 looks'),
    (W, '                    self.l.state_unreadable = True  # (review 4, 5: damage, said as such; the count still fails closed)', '                    pass', 'dfa: load: a non-number unseen count is not said as damage'),
    (W, '                self.looks = {k: {s: _clamped_look(v.get(s, 0) if isinstance(v, dict) else None, s)\n                                  for s in loops.SPLITS} for k, v in looks.items() if isinstance(k, str)}', '                self.looks = {k: {s: _clamped_look(v.get(s, 0), s)\n                                  for s in loops.SPLITS} for k, v in looks.items() if isinstance(k, str) and isinstance(v, dict)}', 'dfa: load: an entry that is not a dict is dropped'),
    # the unreadable state's refusals
    (W, '        if getattr(self.l, "state_unreadable", False):\n            raise WiringError(503, "state unreadable", STATE_UNREADABLE)', '        if False:\n            raise WiringError(503, "state unreadable", STATE_UNREADABLE)', 'dfa: state: a loop launch starts on an unreadable state'),
    (W, '        if action == "shadow" and getattr(self.l, "state_unreadable", False):  # 5.2 DF-A', '        if False:', 'dfa: state: a shadow test starts on an unreadable state'),
    (W, '        if getattr(self.l, "state_unreadable", False):  # 5.2 DF-A\n            return ("state unreadable", STATE_UNREADABLE), None', '        if False:\n            return ("state unreadable", STATE_UNREADABLE), None', 'dfa: state: an A/B starts on an unreadable state'),
    (W, '        if getattr(self.l, "state_unreadable", False):  # 5.2 DF-A: said before any launch is prepared', '        if False:', 'dfa: state: the options do not say it'),
    (LA, '        if not isinstance(doc, dict) or (loops_part is not None and not (', '        if doc is None or (loops_part is not None and not (', 'dfa: state: a JSON list loads as empty'),
    (LA, '                isinstance(loops_part, dict) and loops_part.get("format") == loop_wiring.STATE_FORMAT)):', '                isinstance(loops_part, dict))):', 'dfa: state: loops of another format load as empty'),
    (LA, '        if self.state_unreadable:\n            self.counts["state_held"] += 1\n            return', '        if False:\n            return', 'dfa: state: an unreadable file is written over'),
    (LA, '            if not path.is_file() or path.stat().st_size > self._state_limit():', '            if not path.is_file():', 'dfa: state: a file over the limit is read'),
    # the trimmed save
    (LA, '            if len(raw) <= self._state_limit():', '            if True:', 'dfa: save: a file past the limit is written'),
    (LA, '            if not self.loops.prune_oldest():\n                raise OSError("the launcher state would pass its size limit")', '            if not self.loops.prune_oldest():\n                break', 'dfa: save: a file that cannot fit is written anyway'),
    (W, '            self._prune_run(prunable[0])', '            self._prune_run(prunable[-1])', 'dfa: save: the newest kept run goes first'),
    # the salt carry
    (S, '                    carry(self.salt.pending_hash)', '                    pass', 'dfa: carry: the wipe never carries'),
    (W, '        if getattr(self.l, "state_unreadable", False):  # the counts it holds are unknown and it is never written over', '        if False:', 'dfa: carry: an unreadable state is carried'),
    (H, '                  "and the unseen-look counts are kept."),  # 5.2 DF-A (security 2a)', '                  ""),  # 5.2 DF-A (security 2a)', 'dfa: words: the salt reset does not say what is kept'),
    # the second path, the out-of-range sentence, the room line
    (W, '        return bool(mine) and any(mine & self._roots(r.path) for r in settings.repos if r.id != repo.id)', '        return False', 'dfa: second path: never said'),
    (W, '        lines.append(ALSO_REGISTERED.format(noun=noun))', '        lines.append(ALSO_REGISTERED.format(noun="items"))', 'dfa: words: the second-path line never names the loop\'s noun'),
    (W, '        return bool(mine) and any(mine & self._roots(r.path) for r in settings.repos if r.id != repo.id)', '        return bool(mine) and any(mine & self._roots(r.path) for r in settings.repos)', 'dfa: second path: a lone repo matches itself'),
    (W, '            raise WiringError(400, "out of bounds", OUT_OF_RANGE) from None', '            raise WiringError(400, "out of bounds", "That launch setting is not valid.") from None', 'dfa: words: the out-of-range sentence changes'),
    (W, '             f"{\'try\' if tries == 1 else \'tries\'} at {r} {\'run\' if r == 1 else \'runs\'} per version."]', '             f"{\'try\' if tries == 1 else \'tries\'} at {r} {\'repeat\' if r == 1 else \'repeats\'}."]', 'dfa: words: the room line says repeats'),
    # fix round M1: looks with no card reach the record; a run folds onto the count it started from
    (W, '                base = max(int(total[split]), int(prior.get(split, 0)))', '                base = int(total[split])', 'dfa: fold: a run adds its looks onto a lower state total'),
    (W, '            started.append(int((r.runner.s["run"].get("prior_looks") or {}).get("holdout", 0)) + own)', '            started.append(own)', 'dfa: floor: a live run\'s count leaves out where it started'),
    (W, '            self._lineage_looks(run, run.runner.unseen_looks() + int(c.repeat))', '            pass', 'dfa: looks line: an unseen scoring writes no looks line'),
    (W, '            self._lineage_looks(run, run.runner.unseen_looks() + int(c.repeat))', '            self._lineage_looks(run, run.runner.unseen_looks())', 'dfa: looks line: the scoring about to start is left out'),
    (W, '                if store is None or looks < 1 or lineage.record_looks(store, pin_hash) >= looks:', '                if True:', 'dfa: looks line: never written'),
    (L, '    elif etype == "looks":  # 5.2 DF-A fix round (M1): written ahead of each unseen scoring, card or not\n        pin, looks = data["pin_hash"], data["looks"]', '    elif etype == "looks":  # 5.2 DF-A fix round (M1): written ahead of each unseen scoring, card or not\n        pin, looks = data["pin_hash"], None', 'dfa: record: a looks line counts nothing'),
    (L, '                or not _int(data["looks"], 1, loop_runner.MAX_LOOKS)):', '                or not _int(data["looks"], 0, 10 ** 12)):', 'dfa: record: a zero or huge looks line is accepted'),
    # fix round M2/S3: one history per repo, followed through the links; no copies
    (W, '            if stem is not None and os.path.lexists(self._lineage_dir() / f"{stem}.jsonl"):', '            if False:', 'dfa: links: a linked id never finds the history file'),
    (W, '        repo_id = self._history_id(repo_id)  # 5.2 DF-A fix round (M2): one store per history file', '        pass', 'dfa: links: a linked id reads its own empty store'),
    (W, '                    for member in dict.fromkeys(group):', '                    for member in [new]:', 'dfa: carry: the old ids are not linked back to the new one'),
    (W, '    return out if len(out) <= MAX_ALIASES else [out[0], *out[-(MAX_ALIASES - 1):]]', '    return out[-MAX_ALIASES:]', 'dfa: links: the original id is dropped past the cap'),
    (W, '            ids = {repo_id, *self.aliases.get(repo_id, ())}', '            ids = {repo_id}', 'dfa: cap: a linked id\'s kept runs are not protected'),
    # fix round S1: the collector passes the carry and answers a failed one plainly
    (C, '                                carry=getattr(launcher, "carry_salt", None))', '                                carry=None)', 'dfa: collector: the wipe never carries'),
    (C, '                return 409, {"error": "carry failed", "message": CARRY_REFUSED}', '                raise', 'dfa: collector: a failed carry is an internal error'),
    (SA, '        return self._hmac(self._pending, value)', '        return self._hmac(self._key, value)', 'dfa: carry: the carry gets the old salt\'s hash'),
    # fix round S2: a history file that can't be read
    (W, '        self._require_history(repo.id)  # 5.2 DF-A fix round (S2)', '        pass', 'dfa: history: a launch prepares on an unreadable history'),
    (W, '        self._require_history(v["repo_id"])  # 5.2 DF-A fix round (S2)', '        pass', 'dfa: history: a launch commits on an unreadable history'),
    (W, '            if action == "shadow" and self._history_refused(repo.id):  # 5.2 DF-A fix round (S2)', '            if False:', 'dfa: history: a shadow test is told only "no history"'),
    (W, '            if split == "holdout" and self._history_refused(repo.id):  # 5.2 DF-A fix round (S2)', '            if False:', 'dfa: history: an unseen A/B is told only "no history"'),
    (W, '        if self._history_refused(repo.id):  # 5.2 DF-A fix round (S2)\n            return HISTORY_UNREADABLE', '        if False:\n            return HISTORY_UNREADABLE', 'dfa: history: the options do not say it'),
    # the nits and the words
    (W, '        return max(0, min(lr.MAX_LOOKS, math.ceil(value) if split == "holdout" else int(value)))', '        return max(0, min(lr.MAX_LOOKS, int(value)))', 'dfa: load: an unseen count rounds down'),
    (W, ' or v.get("holdout", 0) < 0\n', '\n', 'dfa: load: a negative unseen count is not said as damage'),
    (W, '    if split == "holdout" and _look_number(value) and value < 0:', '    if False:', 'dfa: load: a negative unseen count reads as 0'),
    (W, '                raise WiringError(400, "out of bounds", OUT_OF_RANGE)', '                raise WiringError(400, "out of bounds", f"{key} is outside its bounds.")', 'dfa: words: a bound names its field'),
    (G, '    return UNSEEN_USED_UP.format(noun=noun or "items")', '    return UNSEEN_USED_UP.format(noun="items")', 'dfa: words: the stop sentence never names the loop\'s noun'),
    (R, '                                                                                need, self.spec.item_noun_plural)),', '                                                                                need)),', 'dfa: words: the run\'s stop line leaves out its noun'),
    (R, '    return WORN_TEXT.format(noun=noun or "items")', '    return WORN_TEXT.format(noun="items")', 'dfa: words: the worn advice never names the loop\'s noun'),
    # final round: only the carry's own failure is "nothing was changed"
    (C, '            except CarryRefused as error:', '            except OSError as error:', 'dfa: wipe: a later OSError is told "nothing was changed"'),
    (S, '                        raise CarryRefused(str(error)) from error', '                        raise', 'dfa: wipe: a failed carry is a plain OSError'),
]
