"""Stage 5.1 C9 stage-end fix round, collector side (docs/v5-stage5-1-plan.md §6-§8): the reviewers' edge cases (E-1,
E-2, E-3, E-4, E-8), security findings (S-1, S-2, S-3) and plain words (U-3 ... U-14) in the loop wiring and runner.

Temp folders and temp git repositories only (the C5b harness, tests/loop_wiring_harness.py); never the real store.
"""

from __future__ import annotations

import _winapi
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.agents import launcher, loop_runner as lr, loop_wiring, loops
from core.agents import loop_gates
from loop_wiring_harness import LH, crash_proposer, events_of, git, idle_proposer, state_doc
from test_agents_b7 import CLI

pytestmark = pytest.mark.timeout(240)


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


class Died(BaseException):
    """The collector dies here (a BaseException: no `except Exception` in the wiring catches it)."""


def restart(h: LH) -> LH:
    h.launcher.close()
    return LH(h.tmp, jobs=h.jobs, clock=h.clock)


def eval_spawns(h: LH) -> list[dict]:
    return [s for s in h.jobs.spawned if s["argv"][0] != str(CLI[0])]


def proposer_spawns(h: LH) -> list[dict]:
    return [s for s in h.jobs.spawned if s["argv"][0] == str(CLI[0])]


def propose_cmd(run, key="w90.i1.c1.propose"):
    return lr.StartChild(key, "propose", None, run.meta["pin"], None, 1, 1,
                         {"number": 1, "commit": run.meta["pin"], "practice": 0.5, "check": 0.5, "artifact": None})


def eval_cmd(run, key="w95.i1.c1.practice"):
    return lr.StartChild(key, "eval", 2, run.meta["pin"], "train", 1, 1)


def junction(link: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))


def loops_dir(h: LH) -> Path:
    return h.store_dir / launcher.LAUNCH_DIR / loop_wiring.LOOPS_DIR


# --- E-1: a crash right after the eval's spawn save ------------------------------------------------------------------------
def test_e1_an_eval_saved_running_before_its_start_reached_the_runner_is_lost_and_run_again(tmp_path):
    h = LH(tmp_path)
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    real = h.wiring._spawn_eval

    def dying(run, child, c):
        real(run, child, c)  # spawned, then saved "running" (the write-ahead right after the spawn)
        raise Died()
    h.wiring._spawn_eval = dying
    with pytest.raises(Died):
        h.wiring.tick()
    saved = next(r for r in state_doc(h)["loops"]["runs"] if r["run_id"] == run_id)
    work = saved["runner"]["work"]
    assert work["started"] and work["launch_id"] is None  # the runner never heard of the start
    assert [c["status"] for c in saved["children"].values()] == ["running"]
    h.jobs.hold_evals = False
    h2 = restart(h)
    run = h2.run(run_id)
    lost = [c for c in run.children.values() if c["status"] == "ended" and c["end"] is None]
    assert len(lost) == 1 and lost[0]["key"] == work["key"] and h2.wiring.counts["lost"] == 1
    s = run.runner.s
    assert s["work"]["key"] != work["key"] and s["work"]["lost"] == 1  # run again once, under a new key
    assert any(c["key"] == work["key"] and c["actual"] > 0 for c in s["costs"])  # its estimate charged
    assert any("lost in a restart" in f["text"] for f in s["feed"])
    h2.drive(run_id)  # never stuck until the loop's time limit
    assert run.runner.pending_card() is not None and run.runner.s["crashes"] == 0


def test_e1_an_eval_whose_own_end_was_saved_before_its_start_reached_the_runner_gets_that_end_not_a_rerun(tmp_path):
    h = LH(tmp_path)
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    real = h.wiring._spawn_eval

    def ended_then_dying(run, child, c):
        real(run, child, c)
        child.update(status="ended", ended_wall=h.wiring._now(), end={"outcome": "error", "cost": 0.01, "message": ""})
        h.wiring._save(run)  # its own end is on disk, the runner's record still lacks the start
        raise Died()
    h.wiring._spawn_eval = ended_then_dying
    with pytest.raises(Died):
        h.wiring.tick()
    saved = next(r for r in state_doc(h)["loops"]["runs"] if r["run_id"] == run_id)
    key = saved["runner"]["work"]["key"]
    assert saved["runner"]["work"]["launch_id"] is None and saved["children"][key]["end"] is not None
    h.jobs.hold_evals = False
    h2 = restart(h)
    run = h2.run(run_id)
    assert h2.wiring.counts["lost"] == 0 and not any("lost in a restart" in f["text"] for f in run.runner.s["feed"])
    assert run.children[key]["delivered"] and any(c["key"] == key for c in run.runner.s["costs"])


@pytest.mark.parametrize("role", ["eval", "propose"])
def test_e1_a_resent_key_whose_launch_never_ended_gets_an_error_end_not_a_second_spawn(tmp_path, role):
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    h.jobs.hold_evals = True
    cmd = eval_cmd(run) if role == "eval" else propose_cmd(run)
    first = h.wiring._start_child(run, cmd)
    assert isinstance(first[0], lr.ChildStarted)
    spawns = len(h.jobs.spawned)
    h.wiring._discard_child(run, run.children[cmd.key])  # as a restart does: ended, no end of its own
    assert run.children[cmd.key]["end"] is None and run.children[cmd.key]["status"] == "ended"
    again = h.wiring._start_child(run, cmd)
    end = lr.EvalEnded(cmd.key, "error", None, None) if role == "eval" else lr.ProposerEnded(cmd.key, False, None, None)
    assert again == [lr.ChildStarted(cmd.key, first[0].launch_id), end]
    assert len(h.jobs.spawned) == spawns  # nothing ran twice


# --- E-2 and S-2: the proposer's worktree -------------------------------------------------------------------------------------
def worktree_gone(h: LH, child: dict) -> bool:
    branches = git(h.loop, "branch", "--list", child["branch"])
    listed = git(h.loop, "worktree", "list", "--porcelain").replace("\\", "/")
    return not os.path.lexists(child["worktree"]) and branches == "" \
        and Path(child["worktree"]).as_posix() not in listed


@pytest.mark.parametrize("failing", ["sparse-checkout", "checkout", "immutable", "link"])
def test_e2_a_proposer_that_fails_after_its_worktree_add_leaves_no_worktree_or_branch(tmp_path, monkeypatch, failing):
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    real = h.launcher.git
    outside = tmp_path / "outside"
    (outside / "keep").mkdir(parents=True)
    (outside / "keep" / "keep.txt").write_text("keep")

    def git_runner(cwd, args, **kw):
        if failing in ("sparse-checkout", "checkout") and failing in args:
            return launcher.GitResult(1)
        done = real(cwd, args, **kw)
        if failing == "link" and "checkout" in args and "sparse-checkout" not in args:
            junction(Path(cwd) / "harness" / "planted", outside / "keep")  # S-2: a link in the checked-out tree
        return done
    h.launcher.git = git_runner
    if failing == "immutable":  # a sparse checkout that leaves the grader files in
        monkeypatch.setattr(loop_wiring.loops, "SPARSE_PATTERNS", ("/*",))
    out = h.wiring._start_child(run, propose_cmd(run))
    child = run.children["w90.i1.c1.propose"]
    assert out == [lr.ProposerEnded("w90.i1.c1.propose", False, None, 0.0)] and proposer_spawns(h) == []
    assert worktree_gone(h, child)
    assert (outside / "keep" / "keep.txt").read_text() == "keep"  # nothing outside went with it


def test_s2_the_proposers_worktree_git_calls_never_write_links(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    real, calls = h.launcher.git, []

    def recording(cwd, args, **kw):
        calls.append(list(args))
        return real(cwd, args, **kw)
    h.launcher.git = recording
    assert isinstance(h.wiring._start_child(run, propose_cmd(run))[0], lr.ChildStarted)
    for verb in ("worktree", "sparse-checkout", "checkout"):
        call = next(c for c in calls if verb in c and (verb != "checkout" or "sparse-checkout" not in c))
        at = call.index("core.symlinks=false")
        assert call[at - 1] == "-c" and at < call.index(verb)


@pytest.mark.parametrize("kind", ["file", "missing", "folder"])
def test_s2_the_writer_is_told_of_notes_only_when_they_were_copied(tmp_path, kind):
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    run.meta["notes"] = {"1": "v1.json"}  # the parent (version 1) has notes on record
    h.wiring._ensure_dirs(run)
    notes = loops_dir(h) / run_id / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    if kind == "file":
        (notes / "v1.json").write_text('{"failures": []}')
    elif kind == "folder":
        (notes / "v1.json").mkdir()
    assert isinstance(h.wiring._start_child(run, propose_cmd(run))[0], lr.ChildStarted)
    prompt = proposer_spawns(h)[-1]["stdin"].data.decode()
    told = f"{loop_wiring.NOTES_DIR}/failures.json" in prompt
    assert told == (kind == "file"), kind


def test_s2_holds_link_finds_a_junction_anywhere_below(tmp_path):
    root = tmp_path / "wt"
    (root / "harness" / "skills").mkdir(parents=True)
    (root / "harness" / "skills" / "a.md").write_text("rule: add\n")
    (root / ".git").write_text("gitdir: x\n")
    assert loop_wiring.holds_link(root) is False
    junction(root / "harness" / "skills" / "deep", tmp_path / "elsewhere")
    assert loop_wiring.holds_link(root) is True
    assert loop_wiring.holds_link(tmp_path / "missing") is True  # unreadable: fail closed


def test_s2_the_failure_notes_are_copied_only_as_plain_files(tmp_path):
    src = tmp_path / "notes" / "v1.json"
    src.parent.mkdir()
    src.write_bytes(b'{"failures": []}')
    wt = tmp_path / "wt"
    wt.mkdir()
    assert loop_wiring.copy_regular(src, wt / "n", "failures.json", 1024) is True
    assert (wt / "n" / "failures.json").read_bytes() == b'{"failures": []}'
    assert loop_wiring.copy_regular(src, wt / "n2", "failures.json", 4) is False  # over the size bound
    assert loop_wiring.copy_regular(tmp_path / "nope.json", wt / "n3", "failures.json", 1024) is False
    outside = tmp_path / "outside"
    junction(wt / "linked", outside)  # the notes folder is a junction: nothing is written through it
    assert loop_wiring.copy_regular(src, wt / "linked", "failures.json", 1024) is False
    assert list(outside.iterdir()) == []
    junction(tmp_path / "srcdir", tmp_path / "srcdir-target")  # a source that is not a regular file
    assert loop_wiring.copy_regular(tmp_path / "srcdir", wt / "n4", "failures.json", 1024) is False
    assert loop_wiring.read_regular(tmp_path / "notes", 1024) is None  # a folder


# --- E-3: stale cards -----------------------------------------------------------------------------------------------------------
def card_of(h: LH, run_id: str) -> dict:
    return h.run(run_id).runner.pending_card()


def prepare(h: LH, run_id: str, decision="approve") -> dict:
    return h.wiring.card_prepare({"run_id": run_id, "card_id": card_of(h, run_id)["id"], "decision": decision})


def test_e3_a_stopped_runs_card_is_still_decided_when_nothing_changed(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=3)
    h.drive(run_id)
    h.wiring.stop({"run_id": run_id})
    done = h.decide(run_id)
    assert done["decision"] == "approve" and done["active_version"] == 2 and done["ref_mirror"] == "ok"


def test_e3_a_newer_run_on_the_repo_makes_an_older_runs_card_stale_for_good(tmp_path):
    h = LH(tmp_path)
    old = h.start_loop(iterations=3)
    h.drive(old)
    p = prepare(h, old)  # prepared before the new run started
    h.wiring.stop({"run_id": old})
    new = h.start_loop()
    card = card_of(h, old)
    assert h.run(old).meta["stale_cards"] == [card["id"]]
    assert [e["data"]["status"] for e in events_of(h, "loop.card") if e["run_id"] == old][-1] == "superseded"
    with pytest.raises(launcher.LaunchError) as late:  # the Hello came after the new run started
        h.wiring.card_commit({"prepare_id": p["prepare_id"], "nonce": p["nonce"],
                              "signature": h.card_sign(p["prepare_id"], p["nonce"], p["summary"])})
    assert late.value.status == 409 and late.value.error == "stale"
    assert late.value.message == loop_wiring.STALE_NEWER_RUN
    with pytest.raises(launcher.LaunchError) as live:
        prepare(h, old)
    assert live.value.message == loop_wiring.STALE_NEWER_RUN
    h.wiring.stop({"run_id": new})
    h2 = restart(h)  # stopped, restarted: still stale (kept in the run's saved record)
    with pytest.raises(launcher.LaunchError) as kept:
        prepare(h2, old)
    assert kept.value.message == loop_wiring.STALE_NEWER_RUN and h2.run(old).runner.s["active"] == 1
    assert loop_wiring.ACTIVE_REF not in git(h.loop, "for-each-ref", "--format=%(refname)")  # never moved


def test_e3_another_live_run_on_the_repo_refuses_even_without_the_mark(tmp_path):
    h = LH(tmp_path)
    old = h.start_loop(iterations=3)
    h.drive(old)
    h.wiring.stop({"run_id": old})
    h.start_loop()
    h.run(old).meta.pop("stale_cards")
    with pytest.raises(launcher.LaunchError) as live:
        prepare(h, old)
    assert live.value.error == "stale" and live.value.message == loop_wiring.STALE_RUNNING


def test_e3_a_live_run_on_another_repo_does_not_make_the_card_stale(tmp_path):
    other = tmp_path / "other"
    from tools import new_loop
    new_loop.new_loop(other)
    h = LH(tmp_path, more_repos=((other, "Other loop"),))
    run_id = h.start_loop(iterations=3)
    h.drive(run_id)
    h.start_loop(repo=h.repo_id_of(other), pin=git(other, "rev-parse", "HEAD"))
    assert prepare(h, run_id)["ok"] is True
    assert "stale_cards" not in h.run(run_id).meta


@pytest.mark.parametrize("answer", ["refusal", "incomplete", "error"])
def test_e3_an_unreadable_active_ref_refuses_the_decision(tmp_path, answer):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    real = h.wiring.loop_git
    # a refused or cut read that looks like "no such ref" (code 1, no output) still refuses: it was never read
    bad = {"refusal": SimpleNamespace(code=1, out=b"", complete=True, refusal="no"),
           "incomplete": SimpleNamespace(code=1, out=b"", complete=False, refusal=None),
           "error": SimpleNamespace(code=128, out=b"", complete=True, refusal=None)}[answer]
    h.wiring.loop_git = lambda cwd, args, **kw: bad if loop_wiring.ACTIVE_REF in args and "rev-parse" in args \
        else real(cwd, args, **kw)
    with pytest.raises(launcher.LaunchError) as unchecked:
        prepare(h, run_id)
    assert unchecked.value.error == "stale" and unchecked.value.message == loop_wiring.STALE_UNCHECKED


def test_e3_after_an_approval_in_the_same_run_the_ref_where_it_left_it_is_not_stale(tmp_path):
    """The next card's `against` is the approved version. 5.2 D3: the approval moved no ref, so the ref is still where
    the launch read it (here: none), where this run left it: not stale; moved by hand, it is."""
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=3)
    run = h.run(run_id)
    h.drive(run_id)
    h.decide(run_id)
    assert run.meta["mirror_expect"] == loop_wiring.ZERO_OID
    assert git(h.loop, "for-each-ref", "--format=%(objectname)", loop_wiring.ACTIVE_REF) == ""
    later = {"id": f"{run_id}:card99"}
    with run.lock:
        assert h.wiring._stale_reason(run, later) is None
    git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, run.meta["pin"])  # moved back by hand: stale
    with run.lock:
        assert h.wiring._stale_reason(run, later) == loop_wiring.STALE_MOVED


# --- E-4 and S-1: pruning and leftovers -------------------------------------------------------------------------------------
def test_e4_pruning_skips_runs_with_a_waiting_card_or_a_live_child_and_removes_the_folder(tmp_path, monkeypatch):
    h = LH(tmp_path)
    plain = h.start_loop()
    h.wiring.stop({"run_id": plain})  # stopped, nothing waiting
    folder = loops_dir(h) / plain
    (folder / "notes").mkdir(parents=True, exist_ok=True)
    (folder / "notes" / "v1.json").write_text("{}")
    carded = h.start_loop(iterations=3)  # the newest run on the repo: its card can still be decided
    h.drive(carded)
    h.wiring.stop({"run_id": carded})  # stopped, its card still waiting
    h.clock.advance(1)
    h.wiring.tick()  # the killed child's end arrives: only the card holds it now
    assert h.run(carded).busy() == 0 and h.run(carded).runner.pending_card() is not None
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 1)
    h.wiring.dump()
    assert carded in h.wiring.runs and plain not in h.wiring.runs and not folder.exists()
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 0)
    h.wiring.dump()
    assert carded in h.wiring.runs  # its waiting card holds it, even with room for none
    busy = h.start_loop()  # (this makes the carded run's card stale: see the next test)
    before = len(proposer_spawns(h))  # (the first run's proposers are in the list too)
    h.drive(busy, propose=idle_proposer, until=lambda: len(proposer_spawns(h)) > before)
    h.wiring.stop({"run_id": busy})
    assert h.run(busy).busy() == 1  # the killed proposer's end has not come yet
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 0)
    h.wiring.dump()
    assert busy in h.wiring.runs
    h.clock.advance(1)
    h.wiring.tick()  # its end arrives
    h.wiring.dump()
    assert busy not in h.wiring.runs and not (loops_dir(h) / busy).exists()


def test_s1_a_runs_notes_go_when_it_ends(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=3)
    h.drive(run_id)
    notes = loops_dir(h) / run_id / "notes"
    assert notes.is_dir()
    (notes / "tried-v1.json").write_text("{}")
    h.wiring.stop({"run_id": run_id})
    assert not notes.exists()


def test_s1_a_stopped_runs_late_eval_end_writes_no_notes(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    out = tmp_path / "evalout" / "x.json"
    out.parent.mkdir()
    out.with_name("x.failures.json").write_text('{"failures": []}')
    child = {"split": "train", "version": 2, "out": str(out), "key": "w9.i1.c1.practice", "launch_id": "x"}
    file = SimpleNamespace(artifact="x.failures.json", runs=[])
    h.wiring._ensure_dirs(run)
    h.wiring._eval_side_effects(run, child, file)  # running: the notes are kept for the next writer
    assert run.meta["notes"] == {"2": "v2.json"} and (loops_dir(h) / run_id / "notes" / "v2.json").is_file()
    h.wiring.stop({"run_id": run_id})
    run.meta["notes"] = {}
    h.wiring._eval_side_effects(run, child, file)
    assert run.meta["notes"] == {} and not (loops_dir(h) / run_id / "notes").exists()


def test_s1_orphan_run_folders_are_swept_at_the_start_and_nothing_outside(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    top = loops_dir(h)
    top.mkdir(parents=True, exist_ok=True)
    orphan = top / str(uuid.uuid4())
    (orphan / "notes").mkdir(parents=True)
    (orphan / "notes" / "v1.json").write_text("{}")
    other = top / "not-a-run"
    other.mkdir()
    outside = tmp_path / "outside"
    (outside / "keep.txt").parent.mkdir(parents=True)
    (outside / "keep.txt").write_text("keep")
    linked = top / str(uuid.uuid4())
    junction(linked, outside)  # a run-named junction: refused, never followed
    (top / run_id).mkdir(exist_ok=True)
    h2 = restart(h)
    assert not orphan.exists() and other.is_dir() and (top / run_id).is_dir()
    assert os.path.lexists(linked) and (outside / "keep.txt").read_text() == "keep"
    assert h2.wiring._sweep_orphans() == 0


def test_s1_remove_folder_in_never_leaves_its_folder(tmp_path):
    top = tmp_path / "top"
    (top / "a" / "b").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    assert loop_wiring.remove_folder_in(top, "a") is True and not (top / "a").exists()
    assert loop_wiring.remove_folder_in(top, "missing") is True
    for name in ("..", ".", "", "a/b", "a\\b"):
        assert loop_wiring.remove_folder_in(top, name) in (False, True) and outside.exists()
    assert loop_wiring.remove_folder_in(top, "..") is False and top.exists()
    junction(top / "j", outside)
    assert loop_wiring.remove_folder_in(top, "j") is False and (outside / "keep.txt").exists()
    (top / "inner").mkdir()
    (top / "inner" / "keep.txt").write_text("keep")
    junction(top / "k", top / "inner")  # a junction to a folder inside top: still refused, never walked into
    assert loop_wiring.remove_folder_in(top, "k") is False and (top / "inner" / "keep.txt").exists()
    junction(tmp_path / "jtop", top)  # the top itself a junction: refused
    (top / "c").mkdir()
    assert loop_wiring.remove_folder_in(tmp_path / "jtop", "c") is False and (top / "c").is_dir()
    (top / "f").write_text("x")  # a file is not a folder
    assert loop_wiring.remove_folder_in(top, "f") is False and (top / "f").is_file()


# --- S-3: the goal is free text ------------------------------------------------------------------------------------------------
def test_s3_the_goal_is_masked_at_semi_and_full(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    goal = h.run(run_id).runner.spec.goal
    name = h.run(run_id).runner.spec.name
    assert goal and goal != name
    for privacy, want in (("off", goal), ("semi", None), ("full", None), ("bogus", None)):
        assert h.wiring.list_rows(privacy)["loops"][0]["goal"] == want, privacy
    for privacy, want in (("off", goal), ("semi", None), ("full", None)):
        detail = h.wiring.detail({"run_id": run_id, "privacy": privacy})
        assert detail["loop"]["goal"] == want and detail["loop"]["name"] == name
    assert h.wiring.detail({"run_id": run_id})["loop"]["goal"] is None  # the default is full
    for privacy in ("semi", "full"):
        summary = h.wiring.card_prepare({"run_id": run_id, "card_id": card_of(h, run_id)["id"], "decision": "approve",
                                         "privacy": privacy})["summary"]
        assert goal not in summary and f"Loop: {name} (run " in summary
    off = h.wiring.card_prepare({"run_id": run_id, "card_id": card_of(h, run_id)["id"], "decision": "approve",
                                 "privacy": "off"})["summary"]
    assert f"Loop: {goal} (run " in off
    assert h.run(run_id).runner.spec.goal == goal  # the runner's own record is untouched


def test_s3_the_launch_summary_shows_the_goal_only_at_off(tmp_path):
    h = LH(tmp_path)
    spec_goal = name = None
    for privacy in ("off", "semi", "full"):
        summary = h.wiring.prepare(h.body(privacy=privacy))["summary"]
        line = next(x for x in summary.splitlines() if x.startswith("Loop: "))
        if privacy == "off":
            spec_goal, name = line[len("Loop: "):].split(" (", 1)[0], line.split("(", 1)[1].split(",", 1)[0]
            assert spec_goal and spec_goal != name
        else:
            assert line.startswith(f"Loop: {name} (run ") and spec_goal not in summary, privacy


# --- E-5: the run's start time --------------------------------------------------------------------------------------------------
def test_e5_the_list_row_and_the_detail_serve_the_runs_start_time(tmp_path):
    h = LH(tmp_path)
    at = h.clock.wall()
    run_id = h.start_loop()
    h.drive(run_id)
    assert h.clock.wall() > at  # the run went on after its start
    started = h.run(run_id).runner.s["run"]["started_at"]
    assert started == float(at)
    assert h.wiring.list_rows("off")["loops"][0]["started_at"] == started
    detail = h.wiring.detail({"run_id": run_id})
    assert detail["started_at"] == started and min(e["at"] for e in detail["feed"]) >= started


# --- reviewer round ------------------------------------------------------------------------------------------------------------
def test_a_stopped_run_whose_card_went_stale_can_be_pruned(tmp_path, monkeypatch):
    h = LH(tmp_path)
    old = h.start_loop(iterations=3)
    h.drive(old)
    h.wiring.stop({"run_id": old})
    h.clock.advance(1)
    h.wiring.tick()  # the killed child's end arrives: only the card holds the run
    assert h.run(old).busy() == 0
    monkeypatch.setattr(loop_wiring, "MAX_RUNS_KEPT", 1)
    h.wiring.dump()
    assert old in h.wiring.runs  # a card that can still be decided holds the run
    new = h.start_loop()
    h.wiring.stop({"run_id": new})
    h.clock.advance(1)
    h.wiring.tick()
    h.wiring.dump()
    assert old not in h.wiring.runs and not (loops_dir(h) / old).exists() and new in h.wiring.runs


def test_the_snapshot_git_calls_never_write_links(tmp_path):
    calls = []

    def fake(cwd, args):
        calls.append(list(args))
        if "symbolic-ref" in args:
            return SimpleNamespace(code=0, out=b"refs/heads/b\n")
        if "rev-parse" in args:
            return SimpleNamespace(code=0, out=(b"a" if len(calls) < 3 else b"b") * 40 + b"\n")
        return SimpleNamespace(code=1 if "diff" in args else 0, out=b"")
    assert loop_wiring.snapshot_worktree(fake, str(tmp_path), "b", "k") == "b" * 40
    for verb in ("add", "diff", "commit"):
        call = next(c for c in calls if verb in c)
        at = call.index("core.symlinks=false")
        assert call[at - 1] == "-c" and at < call.index(verb), verb


def test_remove_folder_in_checks_the_name_and_the_top_before_anything(tmp_path):
    top = tmp_path / "top"
    top.mkdir()
    for name in ("C:x", "a:b", None, ".."):
        assert loop_wiring.remove_folder_in(top, name) is False
    junction(tmp_path / "jtop", top)
    assert loop_wiring.remove_folder_in(tmp_path / "jtop", "missing") is False  # a linked top is refused outright
    assert loop_wiring.remove_folder_in(tmp_path / "nowhere", "missing") is True  # nothing there to remove
    (tmp_path / "file").write_text("x")
    assert loop_wiring.remove_folder_in(tmp_path / "file", "missing") is False  # a top that is not a folder


# --- plain words -----------------------------------------------------------------------------------------------------------
def test_u8_an_unseen_score_line_says_how_it_was_judged(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    run = h.run(run_id)
    card = run.runner.pending_card()
    feed = [f["text"] for f in run.runner.s["feed"]]
    unseen = [t for t in feed if t.startswith(f"Version {card['version']} scored ") and "unseen" in t]
    assert unseen and unseen[0].endswith(": better than version 1, beyond the noise"), feed
    assert all(not t.endswith(":") for t in feed)


def test_u8_an_unseen_score_with_a_failed_check_says_not_judged():
    from tests.loop_runner_fakes import Sim
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.holdout(0.9, checks={"no_overlap_with_fixed": False})
    feed = sim.feed()
    assert any(t.startswith("Version 6 scored 0.900 on unseen") and t.endswith(": not judged") for t in feed), feed
    assert any(t.startswith("Version 6 rejected by the rules: it broke the rule") for t in feed)


def test_u5_u14_the_launch_summary_reads_plain_first_and_technical_last(tmp_path):
    h = LH(tmp_path)
    lines = h.wiring.prepare(h.body(iterations=2, best_of=2, privacy="off"))["summary"].split("\n")
    spec_runs_code = lines[1].startswith("It runs agent-written code")
    assert lines[1] == ("It runs agent-written code up to 4 times." if spec_runs_code else
                        "It runs no agent-written code: the writer model only edits harness/ files, and the grader "
                        "scores them.")
    tech = lines.index("Technical:")
    assert "Models: writer sonnet, grader haiku" in lines[:tech]
    assert tech > lines.index(next(x for x in lines if x.startswith("Tries: ")))
    assert all("proposer" not in x and "checker" not in x for x in lines[:tech])


def test_e8_a_superseding_card_summary_names_the_parent_it_builds_on(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    run = h.run(run_id)
    card = dict(run.runner.pending_card())
    assert card["parent"] == card["against"]  # the usual case: both the active version
    with run.lock:
        summary = loop_wiring.card_summary(run, {**card, "parent": 7, "replaces": "an-older-card"}, True, "off",
                                           "0" * 40 + ":" + "1" * 64, "none")
    assert f"better than the active version {card['against']} on " in summary and "builds on version 7" in summary


def test_u8_the_judged_words_cover_every_label():
    r = lr.LoopRunner.__new__(lr.LoopRunner)
    words = {label: lr.LoopRunner._judged_words(r, {"judgement": {"label": label, "against": 4}})
             for label in lr.NOISE_LABELS}
    assert words == {"better": "better than version 4, beyond the noise",
                     "worse": "worse than version 4, beyond the noise",
                     "within_noise": "within the noise of version 4"}
    assert lr.LoopRunner._judged_words(r, {"judgement": None}) == "not judged"


def test_u3_u10_the_gate_reasons_in_plain_words():
    paired = loop_gates.gate_paired({f"i{n}": 0.0 for n in range(8)}, {f"i{n}": (1.0 if n < 4 else 0.0) for n in range(8)},
                               noise_floor_passed=True, direction="max", noun="day", noun_plural="days")
    assert paired.reason == "Only 4 days changed between versions; at least 5 must change to tell it from luck"
    assert lr.reason_code(paired) == "too_few_changed"
    hard = loop_gates.gate_hard_checks([{"no_network_calls": False}])
    assert hard.reason == "It broke the rule 'no network calls'" and lr.reason_code(hard) == "failed_check"


def test_the_summaries_and_feed_use_writer_and_grader(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id, propose=crash_proposer,
            until=lambda: any("crashed" in f["text"] for f in h.run(run_id).runner.s["feed"]))
    feed = json.dumps([f["text"] for f in h.run(run_id).runner.s["feed"]])
    assert "the writer stopped with an error" in feed and "proposer" not in feed and "checker" not in feed
