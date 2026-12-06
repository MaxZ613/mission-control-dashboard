"""Stage 5.2 DF-A: the stage-end review's trust-line fixes (docs/briefs/s5-2-df-d9-fixes.md, "DF-A").

1. The unseen-look count for a repo and pin never reads below the lineage record (each version's unseen_looks, each
   ended unseen A/B's looks); a state file that exists but can't be read refuses loop launches, shadow tests and A/Bs
   with one sentence and is never written over; saving trims kept runs so the file always loads; a malformed count is
   clamped, never a reason to drop the entry.
2. A salt reset carries every repo's counts and history to the id its path has under the new salt, or the wipe is
   refused before anything changes; a second path of the same loop repo is named in the launch summary.
3. The backend's plain words (the agreed room line, the worn line, no git ref names, "shadow test").

Tidy cases (one rule each) first, then the realistic restart: two runs, a shadow test and A/Bs on both splits, then the
state file lost or damaged. Temp folders, fake jobs and the fixture loops only: never a real state, salt or key file.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from core.agents import hello_gate, launcher
from core.agents import lineage as lg
from core.agents import loop_gates
from core.agents import loop_runner as lr
from core.agents import loop_wiring as W
from core.agents.salt import Salt
from core.agents.store import Store

pytestmark = pytest.mark.timeout(900)

NOW = 5_000_000.0
PIN, PIN2 = "c" * 64, "d" * 64
NR = lg.NOT_RECORDED


# --- tidy: the record's count (lineage.record_looks) ------------------------------------------------------------------
def _entry(i: int, looks, pin=PIN, run="r1"):
    c, t = f"{1000 + i:040x}", f"{2000 + i:064x}"
    vid = lg.version_id(c, t)
    return vid, [
        ("entry.created", NOW + i, {"id": vid, "commit": c, "tree_hash": t, "rules_id": t, "made_from": None,
                                    "parent_id": None, "source": "run", "state": "rejected", "decision": "gate",
                                    "was_active": False, "edit": None, "first_seen": NOW + i}),
        ("appearance.added", NOW + i, {"id": vid, "appearance": {
            "run_id": run, "number": 10 + i, "iteration": 1, "status": "turned_down", "parent_id": None,
            "scores": {"train": None, "dev": None, "holdout": None}, "judgement": None, "gates": [], "cost_usd": 0.0,
            "unseen_looks": looks, "seeds": {"eval": NR, "start_id": NR, "writer": lg.WRITER_SEED},
            "loop_version_id": None, "pin_hash": pin, "loop_sha": None, "proposed_at": NOW + i, "decided_at": None}})]


def _ab(ab_id: str, action: str, split="holdout", looks=2, pin=PIN):
    started = action == "ab_started"
    a, b = f"{'1' * 40}:none", f"{'2' * 40}:none"
    return ("ab", NOW, {"ab_id": ab_id, "action": action, "a": a, "b": b, "split": split,
                        "purpose": lg.AB_PURPOSE if started else None,
                        "numbers": {"pin_hash": pin, "items": 4, "cost_cap_usd": 2.0, "spent_usd": 0.0,
                                    "looks": 0 if started else looks, "verdict": "running" if started else "failed",
                                    "improvement": None, "bar": None, "a_mean": None, "b_mean": None}})


def _fold(events) -> lg.Store:
    return lg.fold(lg.encode_events(events)[0])


def test_a_versions_unseen_looks_raise_the_records_count_for_its_pin_only():
    _v1, e1 = _entry(1, 3)
    _v2, e2 = _entry(2, 5)
    _v3, e3 = _entry(3, 9, pin=PIN2)
    store = _fold([*e1, *e2, *e3])
    assert lg.record_looks(store, PIN) == 5 and lg.record_looks(store, PIN2) == 9
    assert lg.record_looks(store, "e" * 64) == 0 and lg.record_looks(None, PIN) == 0


def test_an_older_smaller_count_never_lowers_it_and_a_missing_one_counts_nothing():
    _v1, e1 = _entry(1, 6)
    _v2, e2 = _entry(2, 2)
    _v3, e3 = _entry(3, None)
    assert lg.record_looks(_fold([*e1, *e2, *e3]), PIN) == 6


def test_a_version_of_a_migrated_run_with_no_recorded_pin_counts_nothing():
    _v1, e1 = _entry(1, 4, pin=NR)
    assert _fold(e1).pin_looks == {}


def test_a_later_state_change_carrying_unseen_looks_raises_the_count():
    vid, e1 = _entry(1, None)
    change = ("state.changed", NOW + 5, {"id": vid, "state": "rejected", "decision": "gate", "was_active": False,
                                         "run_id": "r1", "number": 11, "appearance": {"unseen_looks": 7},
                                         "active_created": None})
    assert lg.record_looks(_fold([*e1, change]), PIN) == 7


def test_an_ended_unseen_ab_adds_its_looks_and_a_start_or_a_check_items_ab_adds_none():
    _v1, e1 = _entry(1, 4)
    events = [*e1, _ab("0123456789abcdef", "ab_started"), _ab("0123456789abcdef", "ab_ended", looks=2),
              _ab("fedcba9876543210", "ab_started", split="dev"),
              _ab("fedcba9876543210", "ab_ended", split="dev", looks=2)]
    assert lg.record_looks(_fold(events), PIN) == 6
    assert lg.record_looks(_fold(events[:2]), PIN) == 4  # started only: nothing scored yet in the record


def test_a_version_made_after_an_ab_already_holds_its_looks_so_none_counts_twice():
    _v1, e1 = _entry(1, 4)
    _v2, e2 = _entry(2, 7)  # its card came later: 4 + the A/B's 2 + its own 1
    events = [*e1, _ab("0123456789abcdef", "ab_started"), _ab("0123456789abcdef", "ab_ended", looks=2), *e2]
    assert lg.record_looks(_fold(events), PIN) == 7


def test_compaction_keeps_the_count_and_no_kept_line_counts_twice():
    rejected = [_entry(i, 2 + i) for i in range(3)]
    events = [ev for _vid, evs in rejected for ev in evs]
    events += [_ab("0123456789abcdef", "ab_started"), _ab("0123456789abcdef", "ab_ended", looks=2)]
    store = _fold(events)
    assert lg.record_looks(store, PIN) == 6  # max 4, then the A/B's 2
    ids = [vid for vid, _evs in rejected]
    _archive, live = lg.compact(store, ids[:2], "a" * 16 + ".archive-1.jsonl", NOW)
    kept = lg.fold(live)
    assert lg.record_looks(kept, PIN) == 6  # the archived versions' looks stay, the kept A/B is not added again
    events_after = [_ab("fedcba9876543210", "ab_started"), _ab("fedcba9876543210", "ab_ended", looks=2)]
    raw, seq, last = lg.to_append(kept, events_after)
    lg.advance(kept, events_after, seq, last)
    assert lg.record_looks(kept, PIN) == 8 == lg.record_looks(lg.fold(live + raw), PIN)
    again = lg.fold(lg.compact(kept, [ids[2]], "a" * 16 + ".archive-2.jsonl", NOW)[1])
    assert lg.record_looks(again, PIN) == 8  # a second compaction too


@pytest.mark.parametrize("header", [{"pin_looks": {PIN: 3}}, {"looks_lines": 1}, {"pin_looks": {"x": 3}, "looks_lines": 0},
                                    {"pin_looks": {PIN: -1}, "looks_lines": 0}, {"pin_looks": {PIN: 3}, "looks_lines": -1}])
def test_an_archive_header_with_a_half_or_bad_count_refuses_the_file(header):
    line = ("archived", NOW, {"archives": [{"file": "a" * 16 + ".archive-1.jsonl", "count": 1}], "archived_count": 1,
                              "max_number": 3, **header})
    with pytest.raises(lg.LineageError):
        _fold([line])


def test_the_worn_lines_say_how_often_the_unseen_items_were_scored_without_a_repin():
    warn = lg.hygiene_view(None, PIN, 5, 7, (5, 7), "days")
    assert warn["state"] == "warn" and warn["line"] == ("The 7 unseen days have been scored 5 times: results are "
                                                        "starting to fit them.")
    worn = lg.hygiene_view(None, PIN, 7, 7, (5, 7), "days")
    assert worn["line"] == ("The 7 unseen days have been scored 7 times: results are starting to fit them. A fresh set "
                            "of unseen days is needed.")
    assert lg.hygiene_view(None, PIN, 1, 7, (1, 7), "days")["line"].startswith("The 7 unseen days have been scored once")
    assert "re-pin" not in worn["line"] and "Ask for" not in worn["line"]


def test_the_worn_and_room_lines_use_the_loops_own_noun_and_items_when_there_is_none():
    worn = lg.hygiene_view(None, PIN, 4, 4, (2, 4), "test cases")
    assert worn["line"] == ("The 4 unseen test cases have been scored 4 times: results are starting to fit them. A fresh "
                            "set of unseen test cases is needed.")
    assert W.unseen_room_lines({"looks": 1, "cap": 4, "repeats": 1, "noun": "test cases"})[0] == (
        "Looks at the unseen test cases: 1 of 4 used under this grader; room for 2 tries at 1 run per version.")
    assert W.unseen_room_lines({"looks": 0, "cap": 4, "repeats": 1})[0].startswith("Looks at the unseen items: ")


# --- tidy: a saved count is clamped, never a reason to drop the entry --------------------------------------------------
@pytest.mark.parametrize("value, split, expect", [
    (3, "holdout", 3), (-4, "holdout", lr.MAX_LOOKS), (-4, "dev", 0), (10 ** 9, "holdout", lr.MAX_LOOKS),
    (2.2, "holdout", 3), (2.7, "dev", 2),
    ("5", "holdout", lr.MAX_LOOKS), (None, "holdout", lr.MAX_LOOKS), (True, "holdout", lr.MAX_LOOKS),
    (float("nan"), "holdout", lr.MAX_LOOKS), ("5", "dev", 0), (-1, "train", 0)])
def test_a_saved_look_count_is_clamped_and_an_unreadable_unseen_one_counts_as_the_cap(value, split, expect):
    assert W._clamped_look(value, split) == expect


# --- the room line, the second path, the wording -----------------------------------------------------------------------
def test_the_room_line_is_the_agreed_sentence():
    lines = W.unseen_room_lines({"looks": 0, "cap": 6, "repeats": 2, "noun": "days"})
    # (the setup takes its own R first: 6 - 2 leaves room for 2 tries at R = 2, loop_gates.unseen_tries)
    assert lines == ["Looks at the unseen days: 0 of 6 used under this grader; room for 2 tries at 2 runs per version."]
    one = W.unseen_room_lines({"looks": 4, "cap": 6, "repeats": 1, "noun": "days", "reused": True, "also_registered": True})
    assert one[0] == "Looks at the unseen days: 4 of 6 used under this grader; room for 2 tries at 1 run per version."
    assert one[1:] == ["The setup reuses the start version's stored unseen scores, so it takes no looks.",
                       "This loop repo is also registered at another path: its looks at the unseen days are counted "
                       "separately."]
    reset = W.unseen_room_lines({"looks": 0, "cap": 6, "repeats": 1, "noun": "days", "last_pin_looks": 3})
    assert reset[1] == "Looks at the unseen days start again at 0 under this grader (3 used under the last one)."
    assert not any("repeat" in line for line in [*lines, *one, *reset])


def test_no_backend_sentence_names_the_git_ref_or_a_bare_shadow():
    for text in (W.ACTIVE_CHANGED, W.STALE_MOVED, W.STALE_UNCHECKED):
        assert "mc-loop/" not in text
    for text in (W.SHADOW_NO_RUN, W.SHADOW_BUSY, W.NO_FRESH, W.NOT_ENOUGH_FRESH):
        assert "shadow test" in text.lower()
    assert "Go live" in W.NO_FRESH and "approve to make it live" not in W.NO_FRESH.lower()
    assert W.REUSE_GONE.endswith("Nothing was started: prepare the launch again.")


def test_the_stop_and_worn_texts_are_the_agreed_sentences_with_the_loops_noun():
    assert loop_gates.used_up_words("days") == ("The unseen days have been scored as often as they safely can be. A "
                                                "fresh set of unseen days is needed to go on")
    assert loop_gates.used_up_words(None).startswith("The unseen items have been scored")
    assert loop_gates.unseen_words(4, 4, "a try needs 1", "test cases") == loop_gates.used_up_words("test cases")
    assert lr.worn_text("days") == "A fresh set of unseen days is needed: results are starting to fit the ones there are"
    assert lr.worn_text() == lr.worn_text("items")
    for text in (loop_gates.used_up_words(), lr.worn_text()):
        assert "re-pin" not in text and "ask for" not in text.lower()
    used = lg.hygiene_view(None, PIN, 4, 4, (2, 4), "test cases")
    assert used["used_up_line"] == loop_gates.used_up_words("test cases")


def test_the_state_and_history_sentences_name_the_file_and_say_the_counts_are_kept():
    assert f"({launcher.STATE_FILE})" in W.STATE_UNREADABLE
    assert "move the file away or delete it" in W.STATE_UNREADABLE and "fresh state" in W.STATE_UNREADABLE
    assert "the unseen-look counts are kept in the loop history" in W.STATE_UNREADABLE
    assert W.HISTORY_UNREADABLE.endswith("Nothing was started.") and "history file" in W.HISTORY_UNREADABLE


# --- tidy: the looks line (fix round M1) ---------------------------------------------------------------------------------
def _looks_line(looks, pin=PIN, run="r1"):
    return ("looks", NOW, {"run_id": run, "pin_hash": pin, "looks": looks})


def test_a_looks_line_raises_the_records_count_for_its_pin_and_never_lowers_it():
    store = _fold([_looks_line(3), _looks_line(2), _looks_line(1, pin=PIN2)])
    assert lg.record_looks(store, PIN) == 3 and lg.record_looks(store, PIN2) == 1
    vid, lines = _entry(1, 2)
    assert lg.record_looks(_fold([_looks_line(5), *lines]), PIN) == 5  # a smaller card later keeps it
    assert store.entries == {} and store.events[-1][0] == "looks"  # (no entry: only the count)


@pytest.mark.parametrize("data", [{"run_id": "r1", "pin_hash": PIN, "looks": 0},
                                  {"run_id": "r1", "pin_hash": "x", "looks": 2},
                                  {"run_id": "r1", "pin_hash": PIN, "looks": 2, "extra": 1},
                                  {"run_id": "r1", "pin_hash": PIN, "looks": "2"}])
def test_a_bad_looks_line_refuses_the_file(data):
    with pytest.raises(lg.LineageError):
        _fold([("looks", NOW, data)])


def test_compaction_keeps_the_looks_lines_count():
    vid, lines = _entry(1, 1)
    store = _fold([*lines, _looks_line(4)])
    _archive, live = lg.compact(store, [vid], "a" * 16 + ".archive-1.jsonl", NOW)
    assert lg.record_looks(lg.fold(live), PIN) == 4


def test_the_salt_reset_sentence_says_loop_history_and_counts_are_kept():
    assert hello_gate.SUMMARIES["wipe_salt"].endswith("Loop history and the unseen-look counts are kept.")
    assert "kept" not in hello_gate.SUMMARIES["wipe"].replace("The salt is kept.", "")


# --- the wiring: shared fixtures ----------------------------------------------------------------------------------------
@pytest.fixture
def no_cap(monkeypatch):
    """Several runs and A/Bs on one small fixture pin pass the hard cap; these cases test the count, not the cap."""
    monkeypatch.setattr(loop_gates, "unseen_cap", lambda n, override=None: 100)


def _refused(fn, *args) -> launcher.LaunchError:
    with pytest.raises(launcher.LaunchError) as caught:
        fn(*args)
    return caught.value


def _tick(h, n=8):
    for _ in range(n):
        h.clock.advance(1)
        h.wiring.tick()


def _record(h):
    return lg.fold(h.wiring._lineage_path(h.repo_id).read_bytes())


def _restart(h):
    from loop_wiring_harness import LH
    h.launcher.close()
    return _opened(LH(h.tmp, jobs=h.jobs, clock=h.clock))


# 5.3 FX1 (test speed): every harness a test made here, closed before the next restore of the shared world (below)
_OPEN: list = []


def _opened(h):
    _OPEN.append(h)
    return h


def _pin_hash(h) -> str:
    return h.wiring._pin_hash_of(h.repo_id, h.wiring.pins[h.repo_id])


def _one_run_fresh(tmp_path):
    from d5_fixture import d5_harness
    from test_loop_d5_wiring import vid_of
    h = _opened(d5_harness(tmp_path))
    run = h.start_loop(iterations=1)
    h.drive(run)
    h.decide(run)
    h.settle(run)
    return h, run, vid_of(h, run, 1), vid_of(h, run, 2)


def _private_paths(root: Path) -> list[tuple[str, bool]]:
    """Every folder and file under `root` that passes the user-only ACL check, as (relative path, is a folder), top down.
    A copy (shutil.copytree) gives files the ACL they inherit from the new parent, not their own, so the presence key,
    the launcher's folder and the other private files would fail their check after a restore (5.3 FX1)."""
    from core.agents import winsec
    found = []
    for folder, dirs, files in os.walk(root):
        for name, is_dir in [(d, True) for d in dirs] + [(f, False) for f in files]:
            path = Path(folder) / name
            try:
                winsec.check_private(path)
            except (OSError, winsec.NotPrivate, winsec.SecurityError):
                continue
            found.append((str(path.relative_to(root)), is_dir))
    if _passes_private(root):
        found.insert(0, (".", True))
    return found


def _passes_private(path: Path) -> bool:
    from core.agents import winsec
    try:
        winsec.check_private(path)
        return True
    except (OSError, winsec.NotPrivate, winsec.SecurityError):
        return False


def _reharden(root: Path, private: list[tuple[str, bool]]) -> None:
    """Give the restored copies the user-only ACL the snapshotted originals had (folders first: os.walk is top down)."""
    from core.agents import winsec
    for rel, is_dir in private:
        (winsec.harden_dir if is_dir else winsec.harden_file)(root / rel)


_WORLD: dict = {}  # one per process (an xdist worker): the finished run's folder snapshot, jobs, clock and ids


def _one_run(tmp_path, fresh=False):
    """The world after one finished loop run (a version proposed, scored on the unseen items, approved, settled), seen
    through a restarted launcher, as _restart gives it.

    5.3 FX1 (test speed): driving that run costs about 60 s of git and eval child processes, and 15 tests here start
    from it (the file took about 20 minutes). It is now driven once per process: the folder is snapshotted with the
    harness's jobs and clock, and each test gets the snapshot restored at the SAME path (the repos, worktrees, settings
    and state hold absolute paths and path-derived ids, so the same path is the same world) and a launcher started over
    it with copies of those jobs and that clock: exactly what _restart does. The private files get their user-only ACL
    back after each copy (a copy inherits its parent's). `fresh` drives a new run in tmp_path: the test that reads the
    live harness's in-memory counts and one salt-reset test keep the never-restarted path covered."""
    import copy
    import shutil

    from loop_wiring_harness import LH, _writable_retry
    if fresh:
        return _one_run_fresh(tmp_path)
    for old in _OPEN:  # the earlier test's harnesses let go of the folder first
        old.launcher.close()
    _OPEN.clear()
    base = tmp_path.parent / "dfa-one-run-world"  # (the process's basetemp: tests run one at a time in it)
    live, snap = base / "w", base / "snapshot"
    if not _WORLD:
        if base.exists():
            shutil.rmtree(base, onexc=_writable_retry)
        live.mkdir(parents=True)  # (as pytest's tmp_path is: a cold template cache builds the loop in place)
        h, run, v1, v2 = _one_run_fresh(live)
        h.launcher.close()
        _OPEN.clear()
        shutil.copytree(live, snap)
        _WORLD.update(jobs=copy.deepcopy(h.jobs), clock=copy.deepcopy(h.clock), ids=(run, v1, v2),
                      private=_private_paths(live))
    else:
        shutil.rmtree(live, onexc=_writable_retry)
        shutil.copytree(snap, live)
        _reharden(live, _WORLD["private"])
    h = _opened(LH(live, jobs=copy.deepcopy(_WORLD["jobs"]), clock=copy.deepcopy(_WORLD["clock"])))
    return (h, *_WORLD["ids"])


def _state_path(h) -> Path:
    return h.launcher._state_path()


# --- the floor from the record --------------------------------------------------------------------------------------------
def test_a_state_count_lower_than_the_record_reads_as_the_record(tmp_path):
    h, _run, _v1, _v2 = _one_run(tmp_path, fresh=True)  # the live harness's own counts (5.3 FX1)
    pin = _pin_hash(h)
    proved = lg.record_looks(_record(h), pin)
    assert proved >= 1 and h.wiring._holdout_looks(h.repo_id, pin) >= proved
    with h.wiring._mu:
        h.wiring.looks.clear()  # (the state's counts lost)
    assert h.wiring._holdout_looks(h.repo_id, pin) == proved
    assert h.wiring.pin({"repo": h.repo_id, "privacy": "semi"})["unseen_room"]["looks"] == proved


def test_a_lost_state_file_restarts_with_the_records_count(tmp_path):
    h, _run, _v1, _v2 = _one_run(tmp_path)
    pin = _pin_hash(h)
    proved = lg.record_looks(_record(h), pin)
    h.launcher.close()
    os.remove(_state_path(h))  # a missing file is a fresh start, never "unreadable"
    from loop_wiring_harness import LH
    h2 = _opened(LH(h.tmp, jobs=h.jobs, clock=h.clock))
    assert h2.launcher.state_unreadable is False and h2.wiring.looks == {}
    assert h2.wiring._holdout_looks(h2.repo_id, pin) == proved


def test_a_cardless_runs_looks_survive_a_lost_state_file(tmp_path):
    """Fix round M1 (the reviewer's repro): a run that stops after its setup made no card; its unseen looks reach the
    record through the looks line written ahead of the scoring."""
    from d5_fixture import d5_harness
    from loop_wiring_harness import crash_proposer
    h = d5_harness(tmp_path)
    run = h.start_loop(iterations=1)
    h.drive(run, propose=crash_proposer, until=lambda: h.run(run).stopped(), ticks=400)
    h.settle(run)
    pin = _pin_hash(h)
    before = h.wiring._holdout_looks(h.repo_id, pin)
    store = _record(h)
    assert before >= 1
    assert lg.record_looks(store, pin) == before
    assert [d["looks"] for t, _a, d in store.events if t == "looks"][-1] == before
    h.launcher.close()
    os.remove(_state_path(h))
    h2 = _restart(h)
    assert h2.wiring._holdout_looks(h2.repo_id, pin) == before


def test_a_malformed_saved_count_keeps_its_entry_clamped(tmp_path):
    h, _run, _v1, _v2 = _one_run(tmp_path)
    key = f"{h.repo_id}:{_pin_hash(h)}"
    h.launcher.close()
    doc = json.loads(_state_path(h).read_text(encoding="utf-8"))
    doc["loops"]["looks"][key] = {"train": "x", "dev": -3, "holdout": 10 ** 9 + 0.5}
    _state_path(h).write_text(json.dumps(doc), encoding="utf-8")
    h2 = _restart(h)
    assert h2.wiring.looks[key] == {"train": 0, "dev": 0, "holdout": lr.MAX_LOOKS}
    assert h2.launcher.state_unreadable is False  # a number out of range is clamped, not damage
    assert _refused(h2.wiring.prepare, h2.body(iterations=1)).error == "unseen used up"


@pytest.mark.parametrize("bad", [{"holdout": "7"}, None, [3], {"holdout": -2}])
def test_an_unreadable_unseen_count_keeps_its_entry_at_the_cap_and_says_the_state_is_damaged(tmp_path, bad):
    h, _run, _v1, _v2 = _one_run(tmp_path)
    key = f"{h.repo_id}:{_pin_hash(h)}"
    h.launcher.close()
    doc = json.loads(_state_path(h).read_text(encoding="utf-8"))
    doc["loops"]["looks"][key] = bad
    _state_path(h).write_text(json.dumps(doc), encoding="utf-8")
    h2 = _restart(h)
    assert h2.wiring.looks[key]["holdout"] == lr.MAX_LOOKS and h2.launcher.state_unreadable is True
    assert _refused(h2.wiring.prepare, h2.body(iterations=1)).message == W.STATE_UNREADABLE


def test_an_unseen_ab_left_running_with_no_kept_progress_records_its_worst_case_looks(tmp_path, no_cap):
    from test_loop_d5_wiring import ab_start
    h, _run, v1, v2 = _one_run(tmp_path)
    pin = _pin_hash(h)
    h.jobs.hold_evals = True
    ab_start(h, v1, v2, "holdout")
    _tick(h, 2)
    before = lg.record_looks(_record(h), pin)
    h.launcher.close()
    doc = json.loads(_state_path(h).read_text(encoding="utf-8"))
    doc["loops"]["ab_progress"] = {}  # (the state lost what the A/B had taken)
    doc["loops"]["looks"] = {}
    _state_path(h).write_text(json.dumps(doc), encoding="utf-8")
    h2 = _restart(h)
    store = _record(h2)
    assert store.ab is None
    (ended,) = [r for r in store.ab_results.values() if r["action"] == "ab_ended"]
    assert ended["numbers"]["looks"] == 2 * loop_gates.AB_REPEATS
    assert lg.record_looks(store, pin) == before + 2 * loop_gates.AB_REPEATS
    assert h2.wiring._holdout_looks(h2.repo_id, pin) == before + 2 * loop_gates.AB_REPEATS


# --- a state file that can't be read --------------------------------------------------------------------------------------
@pytest.mark.parametrize("damage", ["not json", "a list", "loops of another format", "over the limit"])
def test_an_unreadable_state_file_refuses_loops_shadows_and_abs_and_is_never_written_over(tmp_path, damage):
    from test_loop_d5_wiring import ab_prepare
    h, _run, v1, v2 = _one_run(tmp_path)
    h.launcher.close()
    path = _state_path(h)
    doc = json.loads(path.read_text(encoding="utf-8"))
    if damage == "not json":
        path.write_bytes(path.read_bytes()[:-20])
    elif damage == "a list":
        path.write_text("[]", encoding="utf-8")
    elif damage == "loops of another format":
        doc["loops"]["format"] = 99
        path.write_text(json.dumps(doc), encoding="utf-8")
    else:
        launcher.Launcher.state_limit = path.stat().st_size - 1  # (the class default: the restarted launcher reads it)
    try:
        before = path.read_bytes()
        h2 = _restart(h)
        assert h2.launcher.state_unreadable is True and h2.launcher.counts["state_unreadable"] == 1
        err = _refused(h2.wiring.prepare, h2.body(iterations=1))
        assert (err.status, err.error, err.message) == (503, "state unreadable", W.STATE_UNREADABLE)
        assert err.message == ("The dashboard's loop state file (launches.json) could not be read, so no loop can "
                               "start until it is repaired. To repair it, move the file away or delete it, then "
                               "restart the collector: the dashboard then starts a fresh state, and the unseen-look "
                               "counts are kept in the loop history. Nothing was started.")
        assert _refused(ab_prepare, h2, v1, v2, "dev").message == W.STATE_UNREADABLE
        assert _refused(h2.prepare_promotion, "shadow", v2).message == W.STATE_UNREADABLE
        (row,) = [r for r in h2.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h2.repo_id]
        assert row["problem"] == W.STATE_UNREADABLE
        # other pages keep working, and nothing writes over the file
        assert h2.wiring.lineage({"repo": h2.repo_id, "privacy": "semi"})["ok"] is True
        h2.wiring._save(None)
        h2.launcher._save_state()
        assert path.read_bytes() == before and h2.launcher.counts["state_held"] >= 2
    finally:
        launcher.Launcher.state_limit = None


def test_a_repaired_state_file_lets_loops_start_again(tmp_path):
    h, _run, _v1, _v2 = _one_run(tmp_path)
    h.launcher.close()
    good = _state_path(h).read_bytes()
    _state_path(h).write_bytes(b"{")
    h2 = _restart(h)
    assert _refused(h2.wiring.prepare, h2.body(iterations=1)).error == "state unreadable"
    h2.launcher.close()
    _state_path(h).write_bytes(good)  # (the repair)
    h3 = _restart(h2)
    assert h3.launcher.state_unreadable is False
    assert h3.wiring.prepare(h3.body(iterations=1))["purpose"] == launcher.PURPOSE


# --- saving trims so the file always loads -------------------------------------------------------------------------------
def test_saving_past_the_limit_trims_the_oldest_kept_runs_and_the_file_loads(tmp_path, no_cap):
    h, first, _v1, _v2 = _one_run(tmp_path)
    second = h.start_loop(iterations=1, start="pin")
    h.drive(second)
    h.decide(second)
    h.settle(second)
    h.launcher._save_state()
    size = _state_path(h).stat().st_size
    pin = _pin_hash(h)
    count = h.wiring._holdout_looks(h.repo_id, pin)
    try:
        assert first in h.wiring.runs  # (the restarted launcher reloaded it: the trim below is not vacuous)
        launcher.Launcher.state_limit = size - 100  # one run's record must go
        h.launcher._save_state()
        assert _state_path(h).stat().st_size <= size - 100
        assert first not in h.wiring.runs and second in h.wiring.runs  # the oldest first
        assert h.launcher.counts["state_trimmed"] >= 1
        assert h.wiring._holdout_looks(h.repo_id, pin) == count  # its looks were already folded in
        h2 = _restart(h)
        assert h2.launcher.state_unreadable is False and second in h2.wiring.runs
        assert h2.wiring._holdout_looks(h2.repo_id, pin) == count
    finally:
        launcher.Launcher.state_limit = None


def test_a_state_that_cannot_fit_is_never_written(tmp_path):
    h, _run, _v1, _v2 = _one_run(tmp_path)
    h.launcher._save_state()
    before = _state_path(h).read_bytes()
    try:
        launcher.Launcher.state_limit = 50
        with pytest.raises(OSError):
            h.launcher._save_state()
        assert _state_path(h).read_bytes() == before
    finally:
        launcher.Launcher.state_limit = None


# --- the realistic restart: two runs, a shadow test and A/Bs, then the state file lost or damaged -----------------------
@pytest.mark.parametrize("loss", ["deleted", "damaged then repaired by deleting"])
def test_after_a_restart_with_the_state_lost_the_count_is_the_count_before_the_loss(tmp_path, no_cap, loss):
    from loop_wiring_harness import add_rule, crash_proposer
    from test_loop_d5_wiring import ab_start
    from test_s5_2_d3_wiring import two_versions
    h, first, second, v2, v3 = two_versions(tmp_path)
    h.promote("shadow", v3)  # a shadow test (fresh items: never an unseen look)
    _tick(h)
    assert _record(h).shadow_results[v3]["verdict"] in ("no_worse", "worse")
    ab_start(h, v2, v3, "holdout")  # an A/B on the unseen items: 2 looks
    _tick(h)
    ab_start(h, v3, v2, "dev")  # and one on the check items: none
    _tick(h)
    third = h.start_loop(iterations=1, start="pin")  # a third run after the A/Bs
    h.drive(third, propose=add_rule("sub", "mul", "div", "mod"))
    h.decide(third, approve_it=False)
    h.settle(third)
    pin = _pin_hash(h)
    carded = h.wiring._holdout_looks(h.repo_id, pin)
    # (fix round M1) a fourth run whose writer crashes: its setup scores the start version on the unseen items, and it
    # stops with no card, so no version line carries those looks
    fourth = h.start_loop(iterations=1, start="pin", repeats=2)  # (R = 2: no stored scores to reuse)
    h.drive(fourth, propose=crash_proposer, until=lambda: h.run(fourth).stopped(), ticks=400)
    h.settle(fourth)
    store = _record(h)
    before = h.wiring._holdout_looks(h.repo_id, pin)
    assert len(store.ab_results) == 2 and len({a["run_id"] for e in store.entries.values()
                                                for a in e["appearances"]}) >= 3
    assert before > carded  # its setup's looks were counted
    assert lg.record_looks(store, pin) == before  # and the record holds them (its looks line)
    h.launcher.close()
    if loss == "deleted":
        os.remove(_state_path(h))
        h2 = _restart(h)
    else:
        _state_path(h).write_bytes(b'{"version": 1, "loops": ')
        h2 = _restart(h)
        assert h2.launcher.state_unreadable is True
        assert h2.wiring._holdout_looks(h2.repo_id, pin) == before  # read from the record meanwhile
        h2.launcher.close()
        os.remove(_state_path(h))
        h2 = _restart(h2)
    assert h2.wiring._holdout_looks(h2.repo_id, pin) == before
    room = h2.wiring.pin({"repo": h2.repo_id, "privacy": "semi"})["unseen_room"]
    assert room["looks"] == before
    # a run after the loss starts from that count and adds its own on top (never onto a lower state total)
    fifth = h2.start_loop(iterations=1, start="pin")
    h2.drive(fifth, propose=crash_proposer, until=lambda: h2.run(fifth).stopped(), ticks=400)
    h2.settle(fifth)
    own = int(h2.run(fifth).runner.s["looks"][pin]["holdout"])
    assert own >= 1 and h2.wiring.looks[f"{h2.repo_id}:{pin}"]["holdout"] == before + own
    assert h2.wiring._holdout_looks(h2.repo_id, pin) == before + own == lg.record_looks(_record(h2), pin)


# --- the salt reset carries the counts and history -----------------------------------------------------------------------
_OPEN_STORES: list = []


@pytest.fixture(autouse=True)
def _close_stores():
    yield
    while _OPEN_STORES:
        _OPEN_STORES.pop().close()  # (an open sqlite handle warns when a later test collects it)


def _salted_store(tmp_path, h) -> tuple[Store, Salt]:
    salt = Salt.load_or_create(tmp_path / "salt")
    store = Store(tmp_path / "events.db", salt=salt)
    _OPEN_STORES.append(store)
    store.wipe()  # (an empty store)
    return store, salt


def _id_under(salt_key: bytes, path: Path) -> str:
    return Salt._hmac(salt_key, "launch-repo:" + launcher._norm_path(str(path)))


def test_a_salt_reset_links_the_new_id_to_the_one_history_and_count(tmp_path, no_cap):
    from loop_wiring_harness import LH
    h, _run, _v1, v2 = _one_run(tmp_path, fresh=True)  # a never-restarted launcher (the others start restarted)
    h.go_live(v2)
    pin = _pin_hash(h)
    old = h.repo_id
    count = h.wiring._holdout_looks(old, pin)
    old_file = h.wiring._lineage_path(old)
    old_bytes = old_file.read_bytes()
    files_before = sorted(os.listdir(h.wiring._lineage_dir()))
    active = _record(h).active
    store, salt = _salted_store(tmp_path, h)
    salt_id = salt.salt_id
    store.wipe(include_salt=True, carry=h.launcher.carry_salt)
    assert salt.salt_id != salt_id
    new = _id_under(salt._key, h.loop)
    assert new != old
    # nothing is copied: one history file, unchanged, which the new id reads too
    assert sorted(os.listdir(h.wiring._lineage_dir())) == files_before and old_file.read_bytes() == old_bytes
    assert h.wiring._lineage_path(new) == old_file and h.wiring._lineage_store(new) is h.wiring._lineage_store(old)
    assert h.wiring._lineage_store(new).active == active
    assert h.wiring._holdout_looks(old, pin) == h.wiring._holdout_looks(new, pin) == count
    assert h.wiring.aliases[new] == [old] and h.wiring.aliases[old] == [new]
    # the links are in the state file (a restart keeps them)
    h.launcher.close()
    h2 = _opened(LH(h.tmp, jobs=h.jobs, clock=h.clock))
    assert h2.wiring.aliases[new] == [old] and h2.wiring._holdout_looks(new, pin) == count
    # later looks under either id count for both (one loop repo, one count)
    with h2.wiring._mu:
        h2.wiring.looks[f"{old}:{pin}"]["holdout"] = count + 3
    assert h2.wiring._holdout_looks(new, pin) == count + 3
    # history written under the old id after the reset (the settings still name it) is seen through the new id
    h2.wiring._lineage_looks(h2.run(_run), count + 5)
    assert lg.record_looks(h2.wiring._lineage_store(new), pin) == count + 5
    assert h2.wiring._holdout_looks(new, pin) == count + 5


def test_two_salt_resets_in_a_row_keep_one_history_and_the_first_id(tmp_path, no_cap):
    h, _run, _v1, _v2 = _one_run(tmp_path)
    pin = _pin_hash(h)
    orig = h.repo_id
    count = h.wiring._holdout_looks(orig, pin)
    store, salt = _salted_store(tmp_path, h)
    store.wipe(include_salt=True, carry=h.launcher.carry_salt)
    n1 = _id_under(salt._key, h.loop)
    store.wipe(include_salt=True, carry=h.launcher.carry_salt)
    n2 = _id_under(salt._key, h.loop)
    assert len({orig, n1, n2}) == 3
    assert set(h.wiring.aliases[n2]) == {orig, n1} and set(h.wiring.aliases[orig]) == {n1, n2}
    for i in (orig, n1, n2):
        assert h.wiring._lineage_path(i) == h.wiring._lineage_path(orig) and h.wiring._holdout_looks(i, pin) == count


def test_a_second_reset_after_the_repo_was_removed_and_added_again_links_both_old_ids(tmp_path, no_cap):
    """The reviewer's shape: a kept run still names the first id, the settings name another (the id the re-added path
    got), and both map to one new id under the next salt. Linking joins them; nothing collides."""
    h, run, _v1, _v2 = _one_run(tmp_path)
    pin = _pin_hash(h)
    orig = h.repo_id
    other = "h:" + "a" * 16  # (stands for the id the re-added path got under the first new salt)
    with h.wiring._mu:
        h.wiring.runs[run].meta["repo_id"] = other  # a kept run under the other id, same path
        h.wiring.looks[f"{other}:{pin}"] = {"train": 0, "dev": 0, "holdout": 9}
    store, salt = _salted_store(tmp_path, h)
    store.wipe(include_salt=True, carry=h.launcher.carry_salt)  # (no OSError: nothing is written under the new id)
    new = _id_under(salt._key, h.loop)
    assert set(h.wiring.aliases[new]) == {orig, other}
    assert h.wiring._holdout_looks(new, pin) >= 9 and h.wiring._holdout_looks(orig, pin) >= 9


def test_a_carry_that_fails_refuses_the_wipe_before_anything_changes(tmp_path, monkeypatch):
    import test_agents_store as ts
    h, _run, _v1, _v2 = _one_run(tmp_path)
    store, salt = _salted_store(tmp_path, h)
    store.append([ts.usage_event(key="kept")])  # one event: a refused wipe keeps it
    salt_id, salt_bytes = salt.salt_id, (tmp_path / "salt" / "events.salt").read_bytes()
    state_before = _state_path(h).read_bytes()
    files_before = sorted(os.listdir(h.wiring._lineage_dir()))
    pins_before = dict(h.wiring.pins)
    real_save = h.launcher._save_state

    def failing_save():
        raise OSError("disk full")
    monkeypatch.setattr(h.launcher, "_save_state", failing_save)
    from core.agents.store import CarryRefused
    with pytest.raises(CarryRefused):  # its own type (final round): the collector answers only this one plainly
        store.wipe(include_salt=True, carry=h.launcher.carry_salt)
    monkeypatch.setattr(h.launcher, "_save_state", real_save)
    assert store.count() == 1  # the event survives
    assert salt.salt_id == salt_id and (tmp_path / "salt" / "events.salt").read_bytes() == salt_bytes
    assert not (tmp_path / "salt" / "events.salt.new").exists()
    assert sorted(os.listdir(h.wiring._lineage_dir())) == files_before
    assert _state_path(h).read_bytes() == state_before and h.wiring.pins == pins_before
    assert h.wiring.aliases == {}


def test_a_carry_on_an_unreadable_state_refuses_the_wipe(tmp_path):
    h, _run, _v1, _v2 = _one_run(tmp_path)
    h.launcher.close()
    _state_path(h).write_bytes(b"{")
    h2 = _restart(h)
    store, salt = _salted_store(tmp_path, h2)
    salt_id = salt.salt_id
    with pytest.raises(OSError):
        store.wipe(include_salt=True, carry=h2.launcher.carry_salt)
    assert salt.salt_id == salt_id and _state_path(h2).read_bytes() == b"{"


def test_a_plain_wipe_never_calls_the_carry(tmp_path):
    salt = Salt.load_or_create(tmp_path / "salt")
    store = Store(tmp_path / "events.db", salt=salt)
    _OPEN_STORES.append(store)
    called = []
    store.wipe(carry=lambda new_id_of: called.append(1))
    assert called == []
    store.wipe(include_salt=True, carry=lambda new_id_of: called.append(new_id_of("x")))
    assert called == [salt.hash("x")]  # the carry got the NEW salt's hash (now in force)


# --- a second path of the same loop repo ------------------------------------------------------------------------------
def test_a_second_path_of_the_same_loop_repo_is_named_in_the_launch_summary(tmp_path):
    import shutil
    from loop_wiring_harness import LH
    loop = tmp_path / "loop"
    from tools import new_loop
    from loop_wiring_harness import from_template
    from_template(loop, "loop", lambda target, _env: new_loop.new_loop(target))
    clone = tmp_path / "clone"
    shutil.copytree(loop, clone)
    h = LH(tmp_path, more_repos=((clone, "Clone"),))
    lines = h.wiring.prepare(h.body(iterations=1))["summary"].split("\n")
    assert ("This loop repo is also registered at another path: its looks at the unseen questions are counted "
            "separately.") in lines


def test_a_lone_loop_repo_has_no_second_path_line(tmp_path):
    from loop_wiring_harness import LH
    h = LH(tmp_path)
    lines = h.wiring.prepare(h.body(iterations=1))["summary"].split("\n")
    assert not any(line.startswith("This loop repo is also registered") for line in lines)
    assert any(line.startswith("Looks at the unseen ") and line.endswith("run per version.") for line in lines)


# --- a runner range check's own text never reaches the page -----------------------------------------------------------
def test_a_setting_the_runner_refuses_answers_with_the_plain_sentence(tmp_path, monkeypatch):
    from loop_wiring_harness import LH
    h = LH(tmp_path)

    def refuse(**_kw):
        raise lr.RunnerError("plateau must be <= iterations (internal field names)")
    monkeypatch.setattr(lr, "make_run_spec", refuse)
    err = _refused(h.wiring.prepare, h.body(iterations=1))
    assert (err.status, err.message) == (400, "That launch setting is out of range. Nothing was started.")


@pytest.mark.parametrize("bad", [{"iterations": 10 ** 6}, {"repeats": 99}])
def test_a_launch_setting_out_of_bounds_answers_with_the_plain_sentence(tmp_path, bad):
    from loop_wiring_harness import LH
    h = LH(tmp_path)
    err = _refused(h.wiring.prepare, {**h.body(iterations=1), **bad})
    assert (err.status, err.message) == (400, W.OUT_OF_RANGE)


# --- fix round S2: a history file that can't be read --------------------------------------------------------------------
def test_an_unreadable_history_file_refuses_a_launch_a_shadow_test_and_an_unseen_ab(tmp_path):
    from test_loop_d5_wiring import ab_prepare
    h, _run, v1, v2 = _one_run(tmp_path)
    path = h.wiring._lineage_path(h.repo_id)
    h.launcher.close()
    path.write_bytes(b"not a history line\n")
    h2 = _restart(h)
    err = _refused(h2.wiring.prepare, h2.body(iterations=1))
    assert (err.status, err.error, err.message) == (503, "history unreadable", W.HISTORY_UNREADABLE)
    assert _refused(ab_prepare, h2, v1, v2, "holdout").message == W.HISTORY_UNREADABLE
    assert _refused(h2.prepare_promotion, "shadow", v2).message == W.HISTORY_UNREADABLE
    (row,) = [r for r in h2.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h2.repo_id]
    assert row["problem"] == W.HISTORY_UNREADABLE
    assert path.read_bytes() == b"not a history line\n"  # never written over


# --- fix round S1: the collector passes the carry and answers a failed one plainly ----------------------------------------
@pytest.mark.parametrize("fails", [False, True])
def test_the_collector_wipe_carries_and_a_failed_carry_is_a_plain_refusal(tmp_path, fails):
    import test_agents_store as ts
    from core.agents import collector

    class Launcher:
        forgot = 0
        given = None

        def carry_salt(self, new_id_of):
            self.given = new_id_of("launch-repo:x")
            if fails:
                raise OSError("disk full")

        def forget_history(self):
            self.forgot += 1

    salt = Salt.load_or_create(tmp_path / "salt")
    store = Store(tmp_path / "events.sqlite3", salt=salt)
    _OPEN_STORES.append(store)
    store.append([ts.usage_event(key="kept")])
    old_id = salt.salt_id
    c = collector.Collector(store, {}, settings_path=tmp_path / "agents-settings.json")
    c.launcher = Launcher()
    status, body = c._command(collector.Command("wipe", {"include_salt": True}))
    if fails:
        assert (status, body) == (409, {"error": "carry failed", "message": collector.CARRY_REFUSED})
        assert collector.CARRY_REFUSED == ("The salt reset was refused: the loop history could not be carried over. "
                                           "Nothing was changed.")
        assert store.count() == 1 and salt.salt_id == old_id and c.launcher.forgot == 0
    else:
        assert status == 200 and store.count() == 0 and salt.salt_id != old_id
        assert c.launcher.given == salt.hash("launch-repo:x")  # the NEW salt's hash


# --- final round: only the carry's failure answers "Nothing was changed" ----------------------------------------------
def test_an_os_error_after_the_wipe_committed_is_not_answered_as_nothing_changed(tmp_path, monkeypatch):
    import test_agents_store as ts
    from core.agents import collector

    class Launcher:
        forgot = 0

        def carry_salt(self, new_id_of):
            new_id_of("launch-repo:x")

        def forget_history(self):
            self.forgot += 1

    salt = Salt.load_or_create(tmp_path / "salt")
    store = Store(tmp_path / "events.sqlite3", salt=salt)
    _OPEN_STORES.append(store)
    store.append([ts.usage_event(key="gone")])
    c = collector.Collector(store, {}, settings_path=tmp_path / "agents-settings.json")
    c.launcher = Launcher()

    def failing_swap():
        raise OSError("rename failed")  # the salt file swap, after the database commit
    monkeypatch.setattr(salt, "commit_rotation", failing_swap)
    with pytest.raises(OSError) as raised:
        c._command(collector.Command("wipe", {"include_salt": True}))
    assert not isinstance(raised.value, collector.CarryRefused)  # goes on as an internal error, never the 409
    assert store.count() == 0  # the events were already deleted: "Nothing was changed" would have been false
