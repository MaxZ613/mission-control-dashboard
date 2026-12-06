"""Stage 5.2 D9 fix: tests for the eight DF-A planted bugs that `tests/test_s5_2_df_a.py` let through
(docs/briefs/s5-2-d9-dfa-gaps.md). Each test names the planted bug it answers (`tools/mutants/s5_2_df.py`, "dfa: ...").

Small and fast on purpose: the record's rule is a pure fold, and the wiring cases use the C5a runner fakes (synthetic
runs, no eval children) on the light C5b harness, as `tests/test_lineage_d1.py` does. Temp folders and the fixture loop
only: never a real state, salt or history file.
"""
from __future__ import annotations

import hashlib
import uuid

import pytest

from core.agents import launcher
from core.agents import lineage as lg
from core.agents import loop_runner as lr
from core.agents import loop_wiring as W
from loop_runner_fakes import PIN, Sim, commit, tree

pytestmark = pytest.mark.timeout(300)

NOW = 5_000_000.0
REPO_A = "h:" + "a" * 16  # (the synthetic runs' repo: its history file is its own)
KEY_A = f"{REPO_A}:{PIN}"


# --- dfa: record: an A/B start counts too (core/agents/lineage.py) ------------------------------------------------------
def _ab(action: str, looks: int, split="holdout"):
    started = action == "ab_started"
    return ("ab", NOW, {"ab_id": "0123456789abcdef", "action": action, "a": f"{'1' * 40}:none", "b": f"{'2' * 40}:none",
                        "split": split, "purpose": lg.AB_PURPOSE if started else None,
                        "numbers": {"pin_hash": PIN, "items": 4, "cost_cap_usd": 2.0, "spent_usd": 0.0, "looks": looks,
                                    "verdict": "running" if started else "failed", "improvement": None, "bar": None,
                                    "a_mean": None, "b_mean": None}})


def test_only_an_ab_end_line_adds_unseen_looks_even_when_its_start_line_carries_a_number():
    """The start line's `looks` field is format-valid at any count (the wiring writes 0 there today); only the end line
    says what the A/B scored, so a start never adds, and the count is never more than was scored."""
    started = [_ab("ab_started", 6)]
    assert lg.record_looks(lg.fold(lg.encode_events(started)[0]), PIN) == 0
    both = lg.fold(lg.encode_events([*started, _ab("ab_ended", 2)])[0])
    assert lg.record_looks(both, PIN) == 2


# --- the wiring: synthetic runs on the light harness --------------------------------------------------------------------
@pytest.fixture
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


@pytest.fixture
def h(tmp_path, _temp_home):
    from loop_wiring_harness import LH
    harness = LH(tmp_path)
    yield harness
    harness.launcher.close()


def _meta(run_id: str, repo: str, created: float, **extra) -> dict:
    return {"run_id": run_id, "repo_id": repo, "repo_path": "C:/synthetic/loop-repo", "repo_name": "synthetic",
            "pin": "c" * 40, "pin_hash": PIN, "models": {"proposer": "sonnet", "eval": "haiku"},
            "template_version": "d" * 64, "loop_sha": "e" * 64, "created_wall": created, "ref_mirror": "ok",
            "mirror_expect": "0" * 40, "diffs": {}, "notes": {}, "seq": 0, "run_ended": True, "alert": False,
            "driver_sha256": "f" * 64, **extra}


def _run(n: int, repo: str = REPO_A, *, approve=True, stop=True, **meta_over) -> W.LoopRun:
    """One synthetic run (the C5a fakes): its setup (one unseen scoring), then, with `stop`, one candidate (with
    `approve`, its unseen scoring and approval) and the stop; without it, the run is live just after its setup."""
    run_id = str(uuid.UUID(int=500 + n))
    sim = Sim(run_id=run_id, **({"prior_looks": meta_over.pop("prior_looks")} if "prior_looks" in meta_over else {}))
    sim.setup()
    if stop:
        sim.candidate(3000 + n, dev=0.6 if approve else 0.4)
        if approve:
            sim.holdout(0.7)
            sim.send(lr.Decision(f"{run_id}:card1", True))
        sim.send(lr.StopRequested())
    meta = _meta(run_id, repo, 100.0 + n, diffs={commit(3000 + n): {"files": 1, "added": 2, "removed": 0}},
                 **meta_over)
    run = W.LoopRun(meta, sim.runner)
    meta["loop_version_id"] = lg.loop_version_id(lg.lv_fields(meta, sim.s["run"], "f" * 64))
    return run


def _own(run: W.LoopRun) -> int:
    return int(run.runner.s["looks"][PIN]["holdout"])


def _record(h) -> lg.Store:
    return lg.fold(h.wiring._lineage_path(REPO_A).read_bytes())


# --- dfa: floor: a live run's own looks are left out (was d6) -----------------------------------------------------------
# --- dfa: floor: a live run's count leaves out where it started ---------------------------------------------------------
def test_a_live_runs_looks_count_on_top_of_where_it_started_while_its_history_writes_fail(h, monkeypatch):
    """The realistic gap: an earlier run's looks are in the record, the state's count was lost (so the next run started
    from the record's count), and the new run's history writes fail (a full disk) while it scores the unseen items.
    The record then lags; the count must still be where the run started plus what it took, as the run itself says."""
    earlier = _run(1)
    h.wiring.runs[earlier.run_id] = earlier
    h.wiring._save(earlier)
    proved = lg.record_looks(_record(h), PIN)
    with h.wiring._mu:
        h.wiring.looks.clear()  # (the state's counts lost; the synthetic run's end folded nothing in anyway)
    assert proved >= 1

    def refuse(_path, _data):
        raise OSError("No space left on device")
    monkeypatch.setattr(h.wiring, "_lineage_append", refuse)
    live = _run(2, stop=False, run_ended=False, prior_looks={"train": 0, "dev": 0, "holdout": proved})
    assert not live.stopped() and _own(live) >= 1
    h.wiring.runs[live.run_id] = live
    h.wiring._save(live)
    assert h.wiring.counts["lineage_errors"] >= 1 and lg.record_looks(_record(h), PIN) == proved  # (the record lags)
    assert h.wiring._holdout_looks(REPO_A, PIN) == proved + _own(live) == live.runner.unseen_looks()


# --- dfa: prune: a run whose end is not handled is pruned (was fx1) -----------------------------------------------------
def test_a_stopped_run_whose_end_is_not_handled_stays_in_the_state_and_its_looks_still_count(h, monkeypatch):
    """A stopped run whose end has not been handled yet (a crash between its stop and its end) holds looks that are not
    in the repo's count yet: trimming the state must never drop it, only runs whose looks were folded in."""
    monkeypatch.setattr(W, "MAX_RUNS_KEPT", 1)
    unhandled = _run(1, run_ended=False)  # the oldest
    ended = [_run(2), _run(3)]
    for run in (unhandled, *ended):  # (no history written: the count rests on the state alone)
        h.wiring.runs[run.run_id] = run
    assert unhandled.stopped() and not unhandled.busy() and unhandled.runner.pending_card() is None
    assert h.wiring._holdout_looks(REPO_A, PIN) == _own(unhandled) >= 1
    h.wiring._save(None)  # the save trims past MAX_RUNS_KEPT
    assert list(h.wiring.runs) == [unhandled.run_id]  # the ended ones went, the unhandled one stayed
    assert h.wiring._holdout_looks(REPO_A, PIN) == _own(unhandled)


# --- dfa: prune: a pruned run keeps its folder (was c9fix S-1) ----------------------------------------------------------
def test_a_run_trimmed_from_the_state_takes_its_folder_with_it(h, monkeypatch):
    """S-1: a run's folder holds its notes (practice failures, model output): a run the state no longer keeps loses its
    folder at once; a kept run's folder stays."""
    monkeypatch.setattr(W, "MAX_RUNS_KEPT", 1)
    old, kept = _run(1), _run(2)
    top = h.launcher.folder / W.LOOPS_DIR
    for run in (old, kept):
        h.wiring.runs[run.run_id] = run
        (top / run.run_id / "notes").mkdir(parents=True)
        (top / run.run_id / "notes" / "tried-v2.json").write_text("{}", encoding="utf-8")
    h.wiring._save(None)
    assert list(h.wiring.runs) == [kept.run_id]
    assert not (top / old.run_id).exists()
    assert (top / kept.run_id / "notes" / "tried-v2.json").is_file()


# --- salt resets (carry_salt, the launcher's carry before a wipe drops the old salt) ------------------------------------
def _salt(k: int):
    """The k-th new salt's repo-id hash, as the launcher's carry passes it (a test stand-in for Salt's HMAC)."""
    return lambda value: "h:" + hashlib.sha256(f"salt-{k}|{value}".encode("utf-8")).hexdigest()[:16]


def _id_under(k: int, run: W.LoopRun) -> str:
    return _salt(k)("launch-repo:" + launcher._norm_path(run.meta["repo_path"]))


# --- dfa: links: the original id is dropped past the cap ----------------------------------------------------------------
def test_after_more_salt_resets_than_the_link_cap_a_readded_repo_still_reads_its_one_history_and_count(h):
    """The reviewer's shape, kept going: the repo is removed and added again after the first reset (its kept run now
    names that id), then the salt is reset again and again. Past the link cap the newest links are kept, but never the
    loss of the original id, whose file holds the history: the count and history stay found through the run's id.
    (The kept run's id is moved to the re-added id on purpose: an id that is only ever the old side of a carry gets the
    original id appended last in its links, which the newest-first trim keeps anyway; the re-added id's links start
    with the original id, the case the cap's "first is always kept" rule exists for.)"""
    run = _run(1)
    h.wiring.runs[run.run_id] = run
    h.wiring._save(run)
    count = h.wiring._holdout_looks(REPO_A, PIN)
    history = h.wiring._lineage_path(REPO_A)
    assert count >= 1 and history.is_file()
    h.wiring.carry_salt(_salt(1))
    readded = _id_under(1, run)
    with h.wiring._mu:
        run.meta["repo_id"] = readded  # (the id the re-added path got under the first new salt)
    resets = W.MAX_ALIASES + 1
    for k in range(2, resets + 1):
        h.wiring.carry_salt(_salt(k))
    assert len(h.wiring.aliases[readded]) == W.MAX_ALIASES  # (the cap was reached)
    for repo_id in (readded, _id_under(resets, run)):  # the run's id, and the id a re-add would get now
        assert h.wiring._lineage_path(repo_id) == history
        assert h.wiring._holdout_looks(repo_id, PIN) == count
        assert h.wiring.lineage({"repo": repo_id, "privacy": "semi"})["ok"] is True
        assert lg.record_looks(h.wiring._lineage_store(repo_id), PIN) == count


# --- dfa: cap: a linked id's kept runs are not protected ----------------------------------------------------------------
def test_the_history_cap_never_archives_a_version_of_a_kept_run_under_a_linked_id(h):
    """After a salt reset a run kept under the new id writes into the one history file (the original id's). When that
    file passes its cap, the versions of every run the state keeps, under any linked id, stay in the live file (else
    its next sync writes an archived version back)."""
    first, gone = _run(1, approve=False), _run(3, approve=False)
    for run in (first, gone):
        h.wiring.runs[run.run_id] = run
        h.wiring._save(run)
    with h.wiring._mu:
        h.wiring.runs.pop(gone.run_id)  # (a run the state no longer keeps: its turned-down version may be archived)
    h.wiring.carry_salt(_salt(1))
    new = _id_under(1, first)
    later = _run(2, new, approve=False)  # a run under the new id, its candidate turned down (archivable by state)
    candidate = lg.version_id(commit(3002), tree(3002))
    h.wiring.lineage_cap = 1
    h.wiring.runs[later.run_id] = later
    h.wiring._save(later)  # the sync writes into the original id's file, then the cap runs
    store = _record(h)
    assert h.wiring._lineage_path(new) == h.wiring._lineage_path(REPO_A)
    assert store.entries[candidate]["state"] == "rejected"
    archived = {i for a in store.archives
                for i in lg.fold((h.wiring._lineage_dir() / a["file"]).read_bytes()).entries}
    assert candidate not in archived
    assert lg.version_id(commit(3003), tree(3003)) in archived  # (control: the cap did run)
    first_candidate = lg.version_id(commit(3001), tree(3001))
    assert first_candidate in store.entries and first_candidate not in archived  # (kept under the original id too)


# --- dfa: history: a launch commits on an unreadable history ------------------------------------------------------------
def test_a_history_file_found_unreadable_after_the_summary_refuses_the_commit_and_starts_nothing(h):
    """The summary was shown on a readable history; before the Windows Hello approval came back the file was damaged
    and read again (as a failed history write leaves it: the next read takes the file afresh). The commit refuses with
    the history sentence, starts nothing and never writes over the file."""
    h.record_entry(h.head(), "a" * 64, state="rejected")  # (the repo has a history file)
    prepared = h.wiring.prepare(h.body(iterations=1))
    path = h.wiring._lineage_path(h.repo_id)
    path.write_bytes(b"not a history line\n")
    with h.wiring._lineage_mu:
        h.wiring._lineage.pop(h.repo_id, None)
    with pytest.raises(launcher.LaunchError) as caught:
        h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                         "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})
    err = caught.value
    assert (err.status, err.error, err.message) == (503, "history unreadable", W.HISTORY_UNREADABLE)
    assert h.wiring.runs == {} and path.read_bytes() == b"not a history line\n"
