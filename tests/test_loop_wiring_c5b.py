"""Stage 5.1 C5b: the loop runner wired into the launcher (core/agents/loop_wiring.py). docs/briefs/s5-c5b-runner-wiring.md,
Tests: a full loop end to end with fakes (real git temp repos from tools/new_loop.py, a played proposer, the template's
fake model in real eval children), the approve, reject, crash and restart paths, the proposer's isolation, and the
promotion path (only a Hello-proved card commit moves the active version).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from core.agents import launcher, loop_runner as lr, loop_wiring
from loop_wiring_harness import PROPOSER_JSON, SALT_OF, LH, add_rule, commit, crash_proposer, events_of, git, idle_proposer, state_doc
from test_agents_b7 import ALICE, CLI, MALLORY

pytestmark = pytest.mark.timeout(240)
SECRET = "PL" "ANTEDLOOPSECRET9b2e"


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


def active_ref(h: LH) -> str | None:
    try:
        return git(h.loop, "rev-parse", "--verify", "--quiet", loop_wiring.ACTIVE_REF)
    except Exception:  # noqa: BLE001 - no such ref
        return None


def proposer_spawns(h: LH) -> list[dict]:
    return [s for s in h.jobs.spawned if s["argv"][0] == str(CLI[0])]


def eval_spawns(h: LH) -> list[dict]:
    return [s for s in h.jobs.spawned if s["argv"][0] != str(CLI[0])]


# --- the full loop ----------------------------------------------------------------------------------------------------------------
def test_a_full_loop_from_prepare_to_an_approved_version_and_its_ref_mirror(tmp_path):
    h = LH(tmp_path, loop_files={"driver.md": f"Be careful. {SECRET}\n", "harness/README.md": f"notes {SECRET}\n"})
    seen = {}

    def checking(h_, spawned):  # the proposer's isolation, looked at while it "runs"
        wt = Path(spawned["cwd"])
        seen.update(wt=wt, immutable=(wt / "immutable").exists(), private=(wt / "data" / "private").exists(),
                    harness=(wt / "harness").is_dir(), settings=(wt / ".claude" / "settings.json").is_file(),
                    argv=list(spawned["argv"]), env=dict(spawned["env"]), stdin=spawned["stdin"])
        add_rule("sub", "mul")(h_, spawned)

    run_id = h.start_loop()
    h.drive(run_id, propose=checking)
    run = h.run(run_id)
    card = run.runner.pending_card()
    assert card is not None and run.runner.s["active"] == 1
    assert active_ref(h) is None  # nothing moved before the user's decision
    # the proposer: a non-cone sparse worktree without immutable/ (or data/private/), outside the loop repo
    assert seen["immutable"] is False and seen["private"] is False and seen["harness"] and seen["settings"]
    assert not str(seen["wt"]).startswith(str(h.loop))
    argv = seen["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk" and "--setting-sources" in argv
    allowed, denied = launcher._section(argv, "--allowedTools"), set(launcher._section(argv, "--disallowedTools"))
    assert set(allowed) == {"Write(harness/**)", "Edit(harness/**)", *loop_wiring.worktree_read_rules(seen["wt"])}
    assert not {"Read", "Glob", "Grep"} & set(allowed)  # H1: no bare read allow; reads only inside the worktree
    assert {"Bash", "PowerShell", "Agent", "Task", "WebFetch", "WebSearch", "Write(immutable/**)",
            "Edit(driver.md)", "Read(**/immutable/**)"} <= denied
    loop_git = str(h.loop / ".git").replace("\\", "/")
    assert any(r.startswith("Read(//") and loop_git[2:] in r for r in denied)  # the loop repo's own .git, absolute
    # the C5b probe: only the //c/... drive form is honoured on Windows, so every absolute rule comes in that form too
    lower = "Read(//" + loop_git[0].lower() + loop_git[2:]
    assert any(r.startswith(lower) for r in denied)
    assert "Read(~/.claude/**)" in denied  # the template's own denies stay
    # the MissionControl folder needs no deny of its own now: no read allow reaches outside the worktree
    mc = str(h.mc_dir).replace("\\", "/")[2:]
    assert not any(mc in r for r in allowed) and all(str(seen["wt"]).replace("\\", "/")[2:] in r
                                                     for r in allowed if r.split("(")[0] in ("Read", "Glob", "Grep"))
    # the prompt (stdin only): the rendered template and driver.md; the typed values, never free text
    prompt = seen["stdin"].data.decode()
    assert "round 1" in prompt and "version 1" in prompt and SECRET in prompt and SECRET not in " ".join(argv)
    # item 11: the marker on the proposer, and no other MC_ variable
    marker = seen["env"][loop_wiring.MARKER_ENV]
    assert loop_wiring.MARKER_RX.fullmatch(marker) and marker.startswith(f"{run_id}:1:w")
    assert [k for k in seen["env"] if k.upper().startswith("MC_") and k not in ("MC_LOOP_FAKE_MODEL",)] \
        == [loop_wiring.MARKER_ENV]
    # the eval children: venv python -I, the frozen grader from an export, the fixed working folder, the model env
    ev = eval_spawns(h)[0]
    assert ev["argv"][1] == "-I" and ev["argv"][2].endswith("eval.py") and "--cli" in ev["argv"]
    assert Path(ev["cwd"]) == h.store_dir / launcher.LAUNCH_DIR / "loops" / run_id / "work"
    assert ev["env"]["USERPROFILE"] == str(tmp_path / "env" / "userprofile")  # the REAL profile (the CLI's sign-in)
    assert loop_wiring.MARKER_RX.fullmatch(ev["env"][loop_wiring.MARKER_ENV])
    assert ev["env"]["USERNAME"] == "mc-checks" and "System32" in ev["env"]["PATH"]
    # approve with Hello: the run builds on it; 5.2 D3: the ref moves only when it goes live (its own Hello step)
    done = h.decide(run_id, approve_it=True)
    assert done["decision"] == "approve" and done["active_version"] == card["version"] and done["ref_mirror"] == "ok"
    approved = run.runner._version(card["version"])
    assert active_ref(h) is None
    accepted = events_of(h, "harness.accepted")
    assert [e["data"]["by"] for e in accepted] == ["user"] and accepted[0]["data"]["version"] == card["version"]
    h.drive(run_id, until=lambda: run.stopped())
    assert run.runner.s["stop_reason"] == "iterations"
    h.go_live()
    assert active_ref(h) == approved["commit"]
    ended = events_of(h, "run.ended")
    assert len(ended) == 1 and ended[0]["data"]["outcome"] == "success" and ended[0]["run_id"] == run_id
    assert [e["data"]["status"] for e in events_of(h, "loop.card")] == ["pending", "approved"]
    assert h.wiring.active_children() == 0 and not seen["wt"].exists()  # the worktree went (its branch keeps the commit)
    # events: content-free (ids, numbers and fixed labels): nothing of driver.md, the harness, the repo path
    text = json.dumps(h.events)
    assert SECRET not in text and str(h.loop) not in text and str(h.loop).replace("\\", "/") not in text
    scores = events_of(h, "eval.score")
    assert scores and all(e["data"]["source"] == "dashboard" and e["run_id"] == run_id for e in scores)
    items = [e for e in scores if "item_key" in e["data"]]
    assert items and all(e["data"]["item_key"].startswith("h:") for e in items)
    # the loop page: the detail at each privacy level, with the card's diff
    for privacy, repo in (("off", "Toy loop"), ("semi", "Toy loop"), ("full", None)):
        detail = h.wiring.detail({"run_id": run_id, "privacy": privacy})
        assert detail["meta"] == {"repo": repo, "pin_commit": run.meta["pin"]} and detail["ref_mirror"] == "ok"
        assert SECRET not in json.dumps(detail)
    rows = h.wiring.list_rows("full")["loops"]
    assert [r["run_id"] for r in rows] == [run_id] and rows[0]["active_version"] == card["version"]


def test_turning_a_card_down_leaves_the_active_version_and_the_ref_alone(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    run = h.run(run_id)
    version = run.runner.pending_card()["version"]
    done = h.decide(run_id, approve_it=False)
    assert done["decision"] == "turn_down" and done["active_version"] == 1 and run.runner.s["active"] == 1
    assert active_ref(h) is None and not events_of(h, "harness.accepted")
    rejected = [e for e in events_of(h, "harness.rejected") if e["data"]["by"] == "user"]
    assert len(rejected) == 1 and rejected[0]["data"]["version"] == version
    assert [e["data"]["status"] for e in events_of(h, "loop.card")] == ["pending", "rejected"]


def test_three_crashes_in_a_row_stop_the_loop_with_one_alert(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=6, plateau=6)
    run = h.run(run_id)
    h.drive(run_id, propose=crash_proposer, until=lambda: run.stopped())
    assert run.runner.s["stop_reason"] == "crashes" and len(proposer_spawns(h)) == 3
    ended = events_of(h, "run.ended")
    assert len(ended) == 1 and ended[0]["data"]["outcome"] == "fail"  # the alert, through the normal attention path
    assert [e["data"]["reason"] for e in events_of(h, "loop.stopped")] == ["crashes"]
    h.wiring.tick()
    assert len(events_of(h, "run.ended")) == 1  # once


# --- restarts (contract 6 and 9) -------------------------------------------------------------------------------------------
def restart(h: LH) -> LH:
    h.launcher.close()
    return LH(h.tmp, jobs=h.jobs, clock=h.clock)


def test_a_running_proposer_is_readopted_after_a_restart(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id, propose=idle_proposer, until=lambda: bool(proposer_spawns(h)))
    assert len(proposer_spawns(h)) == 1
    h2 = restart(h)
    run = h2.run(run_id)
    assert run.restarted and any(c["role"] == "propose" and c["status"] == "running" for c in run.children.values())
    add_rule("sub", "mul")(h2, proposer_spawns(h2)[0])  # it finishes after the restart
    h2.drive(run_id)
    assert run.runner.pending_card() is not None and len(proposer_spawns(h2)) == 1  # never started twice


def test_a_proposer_that_ended_while_the_collector_was_down_is_replayed_before_restarted(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id, propose=idle_proposer, until=lambda: bool(proposer_spawns(h)))
    spawned = proposer_spawns(h)[0]
    h.launcher.close()
    wt = Path(spawned["cwd"])
    (wt / "harness" / "skills").mkdir(parents=True, exist_ok=True)
    (wt / "harness" / "skills" / "both.md").write_text("rule: sub\nrule: mul\n", encoding="utf-8")
    h.jobs.finish(spawned["pid"], {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.03})
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    assert h2.wiring.counts["replayed"] == 1
    h2.drive(run_id)
    assert h2.run(run_id).runner.pending_card() is not None and len(proposer_spawns(h2)) == 1


def test_an_eval_lost_at_a_restart_is_run_again_once(tmp_path):
    h = LH(tmp_path)
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    h.wiring.tick()  # the first eval is spawned and "runs"
    assert len(eval_spawns(h)) == 1 and h.jobs.eval_runs == 0
    h.jobs.hold_evals = False
    h2 = restart(h)
    run = h2.run(run_id)
    lost = [c for c in run.children.values() if c["role"] == "eval" and c["status"] == "ended" and c["end"] is None]
    rerun = [c for c in run.children.values() if c["role"] == "eval" and c["status"] == "running"]
    assert len(lost) == 1 and lost[0]["delivered"] and h2.wiring.counts["lost"] == 1
    assert len(rerun) == 1 and rerun[0]["launch_id"] != lost[0]["launch_id"]  # run again at once, by the runner
    h2.drive(run_id)
    assert run.runner.pending_card() is not None and run.runner.s["crashes"] == 0
    assert len(eval_spawns(h2)) == h2.jobs.eval_runs + 1  # the held one, then each eval once


# --- the 9-point contract, one point at a time ----------------------------------------------------------------------------------
def started(h: LH, **over) -> tuple[str, "loop_wiring.LoopRun"]:
    run_id = h.start_loop(**over)
    return run_id, h.run(run_id)


def propose_cmd(run, key="w90.i1.c1.propose"):
    return lr.StartChild(key, "propose", None, run.meta["pin"], None, 1, 1,
                         {"number": 1, "commit": run.meta["pin"], "practice": 0.5, "check": 0.5, "artifact": None})


def test_contract_1_the_same_key_twice_starts_one_child(tmp_path):
    h = LH(tmp_path)
    _id, run = started(h)
    first = h.wiring._start_child(run, propose_cmd(run))
    second = h.wiring._start_child(run, propose_cmd(run))
    assert first == second and isinstance(first[0], lr.ChildStarted) and len(proposer_spawns(h)) == 1


def test_contract_2_every_kill_gets_an_end(tmp_path):
    h = LH(tmp_path)
    _id, run = started(h)
    assert h.wiring._kill_child(run, lr.KillChild("w91.i1.c1.propose", None)) == \
        [lr.ProposerEnded("w91.i1.c1.propose", False, None, 0.0)]
    assert h.wiring._kill_child(run, lr.KillChild("w92.setup.check", "x-1")) == \
        [lr.EvalEnded("w92.setup.check", "error", None, 0.0)]
    h.wiring._start_child(run, propose_cmd(run))
    launch_id = run.children["w90.i1.c1.propose"]["launch_id"]
    assert h.wiring._kill_child(run, lr.KillChild("w90.i1.c1.propose", launch_id)) == []  # its end comes from the poll
    assert launcher.job_name(launch_id) in h.jobs.terminated  # by its job, never a pid
    h.wiring._poll(run)
    assert run.children["w90.i1.c1.propose"]["end"]["ok"] is False and run.children["w90.i1.c1.propose"]["delivered"]


def test_contract_3_an_export_refusal_is_export_error_never_a_crash(tmp_path, monkeypatch):
    h = LH(tmp_path)
    _id, run = started(h)
    tip = commit(h.loop, {"harness/skills/x.md": "rule: sub\n"})

    def refuse(*_a, **_k):
        raise loop_wiring.loops.ExportError("The commit holds a link.")
    monkeypatch.setattr(loop_wiring.loops, "export_harness", refuse)
    facts = h.wiring._pregates(run, lr.RunPreGates("w93.i1.c1.gates", tip, run.meta["pin"]))
    assert facts.export_error == ("harness", "The commit holds a link.")
    monkeypatch.undo()
    monkeypatch.setattr(loop_wiring.loops, "grader_hash_at", refuse)
    facts = h.wiring._pregates(run, lr.RunPreGates("w94.i1.c1.gates", tip, run.meta["pin"]))
    assert facts.export_error == ("grader", "The commit holds a link.") and facts.changed_paths == ("harness/skills/x.md",)


def eval_cmd(run, key="w95.i1.c1.practice", commit_=None):
    return lr.StartChild(key, "eval", 2, commit_ or run.meta["pin"], "train", 1, 1)


def test_contract_4_eval_outcomes(tmp_path, monkeypatch):
    h = LH(tmp_path)
    _id, run = started(h)
    # a grader the eval may not run: grader_refused (a fresh export at the pin, its hash checked)
    run.meta["pin_hash"] = "0" * 64
    out = h.wiring._start_child(run, eval_cmd(run, "w95.i1.c1.practice"))
    assert out[0].outcome == "grader_refused" and h.jobs.eval_runs == 0
    run.meta["pin_hash"] = h.run(_id).runner.s["run"]["pin_hash"]
    # a candidate whose own grader files changed: grader_refused at eval time too
    tampered = commit(h.loop, {"immutable/task.py": "# changed\n"})
    assert h.wiring._start_child(run, eval_cmd(run, "w96.i1.c1.practice", tampered))[0].outcome == "grader_refused"
    # a harness export refused: harness_refused
    def refuse(*_a, **_k):
        raise loop_wiring.loops.ExportError("A link in harness/.")
    monkeypatch.setattr(loop_wiring.loops, "export_harness", refuse)
    got = h.wiring._start_child(run, eval_cmd(run, "w97.i1.c1.practice"))[0]
    assert got.outcome == "harness_refused" and got.message == "A link in harness/."
    monkeypatch.undo()
    # a non-zero exit: error; exit 0 without a valid file: no_file
    h.jobs.hold_evals = True
    for key, code, outcome in (("w98.i1.c1.practice", 1, "error"), ("w99.i1.c1.practice", 0, "no_file")):
        assert isinstance(h.wiring._start_child(run, eval_cmd(run, key))[0], lr.ChildStarted)
        pid = run.children[key]["pid"]
        h.jobs.finish(pid, None, code=code)
        h.wiring._poll(run)
        assert run.children[key]["end"]["outcome"] == outcome


def test_contract_5_runner_events_are_emitted_on_the_loop_run(tmp_path):
    h = LH(tmp_path)
    run_id, run = started(h)
    h.wiring.tick()
    assert [e["run_id"] for e in events_of(h, "loop.started")] == [run_id]
    started_ev = events_of(h, "run.started")[0]
    assert started_ev["data"]["script_name"] == "loop toy-arithmetic" and started_ev["agent"]["kind"] == "script"


def test_contract_7_a_refused_key_is_never_remembered(tmp_path):
    h = LH(tmp_path, max_runs=1)
    _id, run = started(h)
    h.wiring._start_child(run, propose_cmd(run, "w90.i1.c1.propose"))
    out = h.wiring._start_child(run, propose_cmd(run, "w91.i1.c2.propose"))
    assert out == [lr.ChildRefused("w91.i1.c2.propose")] and "w91.i1.c2.propose" not in run.children
    assert h.launcher.active_count() == 1  # a loop child holds a slot; the loop's own record holds none


def test_contract_8_the_child_is_saved_before_it_is_spawned(tmp_path):
    h = LH(tmp_path)
    _id, run = started(h)
    found = []

    def look(argv, env):
        saved = next(r for r in state_doc(h)["loops"]["runs"] if r["run_id"] == run.run_id)
        found.append({k: c["status"] for k, c in saved["children"].items()})
    h.jobs.on_spawn = look
    h.wiring._start_child(run, propose_cmd(run))
    assert found == [{"w90.i1.c1.propose": "starting"}]


def test_contract_9_alive_is_computed_after_the_replay_and_a_lost_child_is_killed(tmp_path):
    h = LH(tmp_path)
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    h.wiring.tick()
    old = next(c for c in h.run(run_id).children.values() if c["role"] == "eval")
    h.jobs.hold_evals = False
    h2 = restart(h)
    run = h2.run(run_id)
    assert run.children[old["key"]]["delivered"] and run.children[old["key"]]["end"] is None
    assert run.runner.s["work"] is None or run.runner.s["work"]["key"] != old["key"]  # re-run under a new key


# --- the promotion path -----------------------------------------------------------------------------------------------------------
def test_only_a_hello_proved_card_commit_moves_the_active_version(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=2)
    h.drive(run_id)
    run = h.run(run_id)
    card = run.runner.pending_card()
    prepared = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve"})
    lines = prepared["summary"].split("\n")  # 5.2 D3: after the two fixed lines (the target, the active commit)
    assert lines[0].startswith("Target: ") and lines[1] == "Active commit: none"
    assert lines[2].startswith("Change: Version") and "Decision: approve version" in prepared["summary"]
    # another key's signature: refused, and the prepared decision is spent
    bad = h.card_sign(prepared["prepare_id"], prepared["nonce"], prepared["summary"], MALLORY)
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.card_commit({"prepare_id": prepared["prepare_id"], "nonce": prepared["nonce"], "signature": bad})
    assert refused.value.status == 403 and run.runner.s["active"] == 1 and active_ref(h) is None
    with pytest.raises(launcher.LaunchError) as replay:
        h.wiring.card_commit({"prepare_id": prepared["prepare_id"], "nonce": prepared["nonce"],
                              "signature": h.card_sign(prepared["prepare_id"], prepared["nonce"], prepared["summary"])})
    assert replay.value.status == 409
    # a proof over another summary: refused
    p2 = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve"})
    with pytest.raises(launcher.LaunchError):
        h.wiring.card_commit({"prepare_id": p2["prepare_id"], "nonce": p2["nonce"],
                              "signature": h.card_sign(p2["prepare_id"], p2["nonce"], p2["summary"] + "x")})
    # two prepared decisions: the first commit wins; the other card prepare is then no longer pending
    p3 = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "turn_down"})
    p4 = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve"})
    h.wiring.card_commit({"prepare_id": p4["prepare_id"], "nonce": p4["nonce"],
                          "signature": h.card_sign(p4["prepare_id"], p4["nonce"], p4["summary"])})
    assert run.runner.s["active"] == card["version"]
    with pytest.raises(launcher.LaunchError) as gone:
        h.wiring.card_commit({"prepare_id": p3["prepare_id"], "nonce": p3["nonce"],
                              "signature": h.card_sign(p3["prepare_id"], p3["nonce"], p3["summary"])})
    assert gone.value.status == 409 and gone.value.error in ("not pending", "unknown decision")
    assert [e["data"]["by"] for e in events_of(h, "harness.accepted")] == ["user"]


def test_c9_the_card_summary_says_how_often_the_unseen_items_were_looked_at(tmp_path):
    """C9 (plan §8.2): the card's Hello summary carries the unseen look count of this grader pin, each run counted."""
    h = LH(tmp_path)
    run_id = h.start_loop()  # R = 1 (the toy loop's 4 unseen questions: with R > 1 the paired check never passes)
    h.drive(run_id)
    run = h.run(run_id)
    card = run.runner.pending_card()
    assert card["looks"] == 2 == run.runner.s["looks"][run.runner.s["run"]["pin_hash"]]["holdout"]  # setup + the try
    lines = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve"})["summary"].split("\n")
    looks = "Unseen looks: the unseen questions have been scored 2 times under this grader pin"
    assert looks in lines and lines.index(looks) == lines.index(next(x for x in lines if x.startswith("Evidence: "))) + 1
    assert loop_wiring._times(1) == "once" and loop_wiring._times(3) == "3 times"


def _toy_items(ops: list[str]) -> list[str]:
    return [json.dumps({"a": 6 + i, "op": op, "b": 3}) + "\n" for i, op in enumerate(ops)]


def test_c9_review_m1_the_card_summary_counts_a_look_made_after_the_card(tmp_path):
    """C9 second review M1: the loop keeps trying while a card waits, so a later try can look at the unseen items again
    without making a card; the Hello summary then says the live count (and the card-time one)."""
    spec = json.loads((Path(launcher.__file__).resolve().parents[2] / "loop-template" / "loop.json").read_text())
    files = {"loop.json": json.dumps({**spec, "rung": "5B"}),  # 5B: a proposal may remove a skill
             **{f"data/dev/q0{i + 1}.json": t for i, t in enumerate(_toy_items(["add", "sub", "sub", "mul"]))},
             **{f"immutable/holdout/q{i + 1:02d}.json": t  # every unseen question (5.2 FB: the template's 12, not 4)
                for i, t in enumerate(_toy_items(["mul"] * spec["splits"]["holdout"]))}}
    h = LH(tmp_path, loop_files=files)
    run_id = h.start_loop(iterations=3, plateau=3)
    run = h.run(run_id)
    turns = iter(["mul", "swap"])

    def play(h_, spawned):
        turn = next(turns, "idle")
        if turn == "idle":  # a third try: left running, so the loop waits there
            return
        if turn == "mul":  # version 2: every unseen question right: a card
            add_rule("mul")(h_, spawned)
            return
        skills = Path(spawned["cwd"]) / "harness" / "skills"
        for old in skills.glob("mul-*.md"):  # version 3 (on 2): mul out, sub in: better on check, not on unseen
            old.unlink()
        add_rule("sub")(h_, spawned)
    h.drive(run_id, propose=play, until=lambda: "3" in run.runner.s["versions"]
            and run.runner._version(3)["status"] in lr.TERMINAL)
    card = run.runner.pending_card()
    v3 = run.runner._version(3)
    assert card is not None and card["version"] == 2 and card["looks"] == 2
    assert v3["gate"]["gate"] == "noise_floor" and v3["scores"]["holdout"] is not None  # it looked, no card
    assert run.runner.s["looks"][run.runner.s["run"]["pin_hash"]]["holdout"] == 3
    lines = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve"})["summary"].split("\n")
    assert ("Unseen looks: the unseen questions have been scored 3 times under this grader pin (2 times when this card "
            "was made)") in lines


def test_c9_review_l5_the_setup_line_names_a_later_start_version(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    h.approve_and_go_live(run_id)  # 5.2 D3: the ref (a pin the launch may name) moves when version 2 goes live
    active = h.run(run_id).runner._version(2)["commit"]
    lines = h.wiring.prepare(h.body(pin=active))["summary"].split("\n")
    assert f"Start version: 2 at commit {active}" in lines
    # 5.2 BR: version 2 was scored on the unseen questions as run 1's pick, under the same grader pin: reused
    assert ("Setup, first: score version 2 once on the practice questions and 3 times on the check questions (to "
            "measure the noise); its score on the unseen questions (1 run) is reused from run 1") in lines
    with h.wiring._mu:
        h.wiring.unseen_scores.clear()  # (nothing stored: the setup scores it on the unseen questions too)
    lines = h.wiring.prepare(h.body(pin=active))["summary"].split("\n")
    assert ("Setup, first: score version 2 once on the practice questions, 3 times on the check questions (to measure "
            "the noise) and once on the unseen questions") in lines


def test_a_proved_decision_for_a_card_closed_meanwhile_is_refused_not_answered_ok(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    run = h.run(run_id)
    card = h.wiring.detail({"run_id": run_id})["card"]
    p = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve"})
    with run.lock:  # the card closes between the prepare and the commit (here: closed in the runner directly)
        run.runner.handle(lr.Decision(card["id"], False), h.wiring._now(), h.wiring._slots)
    with pytest.raises(launcher.LaunchError) as gone:
        h.wiring.card_commit({"prepare_id": p["prepare_id"], "nonce": p["nonce"],
                              "signature": h.card_sign(p["prepare_id"], p["nonce"], p["summary"])})
    assert gone.value.status == 409 and gone.value.error == "not pending"
    assert run.runner.s["active"] == 1 and active_ref(h) is None


def test_the_runner_decision_is_built_in_one_place_only():
    source = Path(loop_wiring.__file__).read_text(encoding="utf-8")
    assert source.count("lr.Decision(") == 1
    body = source[source.index("    def card_commit("):source.index("    def stop(")]
    assert "lr.Decision(" in body and body.index("self._proved(") < body.index("lr.Decision(")


def test_stop_needs_no_hello_and_never_approves(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=3)
    h.drive(run_id)
    run = h.run(run_id)
    assert run.runner.pending_card() is not None
    assert h.wiring.stop({"run_id": run_id}) == {"ok": True, "run_id": run_id, "status": "stopped"}
    assert run.stopped() and run.runner.s["stop_reason"] == "user" and run.runner.s["active"] == 1
    assert not events_of(h, "harness.accepted") and active_ref(h) is None
    assert events_of(h, "run.ended")[0]["data"]["outcome"] == "cancelled"
    with pytest.raises(launcher.LaunchError) as again:
        h.wiring.stop({"run_id": run_id})
    assert again.value.status == 409


def test_a_ref_that_moved_meanwhile_makes_the_card_stale_and_is_never_overwritten(tmp_path):
    """C9 fix round E-3: a ref moved before the decision refuses it (stale); one that moves between the check and the
    update-ref (a race) is still reported, never overwritten, and the state wins."""
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    other = commit(h.loop, {"README.md": "moved\n"})
    git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, other)  # someone moved the branch meanwhile
    with pytest.raises(launcher.LaunchError) as stale:
        h.decide(run_id)
    run = h.run(run_id)
    assert stale.value.error == "stale" and stale.value.message == loop_wiring.STALE_MOVED
    assert run.runner.s["active"] == 1 and active_ref(h) == other
    git(h.loop, "update-ref", "-d", loop_wiring.ACTIVE_REF)  # back where the run left it (no ref): decided again
    done = h.decide(run_id)
    assert done["ref_mirror"] == "ok" and run.runner.s["active"] == done["active_version"] != 1
    assert active_ref(h) is None  # 5.2 D3: an approval moves no ref
    h.settle(run_id)
    real = h.wiring.loop_git

    def racing(cwd, args, **kw):  # the ref moves right before the go-live's update-ref
        if "update-ref" in args:
            git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, other)
        return real(cwd, args, **kw)
    h.wiring.loop_git = racing
    live = h.go_live()
    assert live["ref"] == "differs" and live["active"] is not None  # the record moved; the ref was not overwritten
    assert active_ref(h) == other
    assert h.wiring.detail({"run_id": run_id})["ref_mirror"] == "differs"
    assert h.wiring.counts["mirror_differs"] >= 1


# --- launch: prepare and commit -------------------------------------------------------------------------------------------------
def test_the_launch_summary_says_what_the_user_approves(tmp_path):
    h = LH(tmp_path)
    prepared = h.wiring.prepare(h.body())
    lines = prepared["summary"].split("\n")
    assert lines[0] == "Start an improvement loop (needs Windows Hello)"
    assert lines[1] == ("It runs no agent-written code: the writer model only edits harness/ files, and the grader "
                        "scores them.")
    assert f"Start version: 1 at commit {h.head()}" in lines
    assert "Models: writer sonnet, grader haiku" in lines
    technical = lines.index("Technical:")  # C9 fix round U-14: after the plain lines and the grader files
    assert technical > max(i for i, line in enumerate(lines) if line.startswith("  "))
    assert lines.index("Class: no commands. The writer only reads and edits harness/; the grader runs the frozen "
                       "grader.") > technical
    assert all(lines.index(next(x for x in lines if word in x)) > technical
               for word in ("MC_LOOP_RUN", "dontAsk", "Templates: "))
    assert not any("proposer" in x.lower() or "checker" in x.lower() for x in lines[:technical])
    assert any(line.startswith("Grader: first pin, ") for line in lines)
    assert "  immutable/eval.py" in "\n".join(lines) and any(line.startswith("  loop.json (") for line in lines)
    assert loop_wiring.EXPORT_HONESTY in lines and any("MC_LOOP_RUN" in line for line in lines)
    assert any(line.startswith("Templates: loop-proposer ") for line in lines)
    assert "Repository: Toy loop (id " in prepared["summary"] and prepared["may_run_commands"] is False
    full = h.wiring.prepare(h.body(privacy="full"))["summary"]
    assert "Toy loop" not in full and f"Repository: id {h.repo_id}" in full
    # a loop whose candidates' code runs: the any-command class, with its bound
    spec = json.loads((h.loop / "loop.json").read_text())
    commit(h.loop, {"loop.json": json.dumps({**spec, "runs_candidate_code": True})})
    any_cmd = h.wiring.prepare(h.body(iterations=5, best_of=2))
    assert "Class: any-command. It runs code steered by an agent up to 10 times." in any_cmd["summary"]
    assert any_cmd["summary"].split("\n")[1] == "It runs agent-written code up to 10 times."
    assert any_cmd["may_run_commands"] is True
    # after an approved launch, the next pin lists the grader files changed since
    h.start_loop()
    h.wiring.stop({"run_id": next(iter(h.wiring.runs))})
    commit(h.loop, {"immutable/task.py": (h.loop / "immutable" / "task.py").read_text() + "\n# v2\n"})
    later = h.wiring.prepare(h.body())["summary"]
    assert "Grader changed since the last approved pin: 1 files" in later and "  immutable/task.py (" in later


def test_prepare_refusals(tmp_path):
    h = LH(tmp_path)
    for over, error in (({"iterations": 0}, "out of bounds"), ({"best_of": 4}, "out of bounds"),
                        ({"cost_cap_usd": 1000.0}, "out of bounds"), ({"models": {"proposer": "gpt", "eval": "haiku"}},
                                                                     "not an option"),
                        ({"pin": "0" * 40}, "not an option"), ({"repo": "h:0000000000000000"}, "unknown repo"),
                        ({"start": 1}, "invalid request")):
        with pytest.raises(launcher.LaunchError) as refused:
            h.wiring.prepare(h.body(**over))
        assert refused.value.error == error, over
    h.wiring.has_pytest = lambda _p: False
    with pytest.raises(launcher.LaunchError) as no_pytest:
        h.wiring.prepare(h.body())
    assert no_pytest.value.status == 503 and no_pytest.value.message == loop_wiring.NO_PYTEST


def test_one_loop_per_repo_and_two_at_most(tmp_path):
    h = LH(tmp_path)
    h.start_loop()
    with pytest.raises(launcher.LaunchError) as running:
        h.wiring.prepare(h.body())
    assert running.value.error == "loop running"


def test_a_launch_commit_is_single_use_and_needs_the_proof(tmp_path):
    h = LH(tmp_path)
    prepared = h.wiring.prepare(h.body())
    bad = h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"], MALLORY)
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"], "signature": bad})
    assert refused.value.status == 403 and not h.wiring.runs
    with pytest.raises(launcher.LaunchError) as spent:
        h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                         "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})
    assert spent.value.error == "unknown launch" and not h.wiring.runs


def test_the_pin_and_options_reads(tmp_path):
    h = LH(tmp_path)
    options = h.wiring.options({"privacy": "off"})
    assert options["repos"] == [{"id": h.repo_id, "name": "toy-arithmetic", "goal": "Answer small arithmetic questions "
                                 "correctly", "noun_plural": "questions", "problem": None, "approved": None,
                                 "default_repeats": 2}]  # 5.2 DR: the template's own
    assert options["loop_wall_s"] == 4 * 3600 and options["bounds"]["best_of"] == [1, 3]
    pin = h.wiring.pin({"repo": h.repo_id})
    assert pin["commit"] == h.head() and pin["last_pin"] is None and pin["changed"] is None
    assert {"path": "loop.json"} .items() <= pin["files"][0].items() or any(f["path"] == "loop.json" for f in pin["files"])
    assert pin["defaults"] == {"iterations": 10, "best_of": 1, "cost_cap_usd": 8.0, "plateau": 4, "repeats": 2}  # RG, DR: the template's default
    with pytest.raises(launcher.LaunchError):
        h.wiring.pin({"repo": h.repo_id, "commit": "1" * 40})


# --- loop_wall_s (Hello) ------------------------------------------------------------------------------------------------------------
def test_the_loop_time_limit_is_a_hello_setting(tmp_path):
    h = LH(tmp_path)
    status, body = h.launcher.change_settings({"loop_wall_s": 3600})
    assert status == 403 and body["error"] == "hello required"
    assert h.launcher.change_settings({"loop_wall_s": 30})[0] == 400  # below the bounds
    assert h.launcher.change_settings({"loop_wall_s": 13 * 3600})[0] == 400
    status, prepared = h.launcher.prepare_settings({"change": {"loop_wall_s": 3600}})
    assert status == 200 and "Loop time limit: 4 h -> 1 h" in prepared["summary"]
    message = launcher.settings_message(prepared["change_id"], prepared["nonce"], prepared["doc_sha256"])
    status, _ = h.launcher.commit_settings({"change_id": prepared["change_id"], "nonce": prepared["nonce"],
                                            "signature": ALICE.sign_b64(launcher.SETTINGS_PURPOSE, message)})
    assert status == 200 and h.launcher.settings().loop_wall_s == 3600 and h.launcher.settings_approved()
    run_id = h.start_loop()
    assert h.run(run_id).runner.s["run"]["loop_wall_s"] == 3600
    assert "time limit 1 h (Settings)" in h.wiring.options({})["loop_wall_s"].__str__() or \
        h.wiring.options({})["loop_wall_s"] == 3600


def test_a_hand_edited_loop_time_limit_is_outside_the_approval(tmp_path):
    h = LH(tmp_path)
    doc = json.loads(h.settings_path.read_text())
    doc["loop_wall_s"] = 12 * 3600  # looser than the approved default, without Hello
    h.settings_path.write_text(json.dumps(doc))
    assert h.launcher.settings().loop_wall_s == 12 * 3600 and not h.launcher.settings_approved()
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.prepare(h.body())
    assert refused.value.error == "settings unapproved"


# --- the proposer template (LOOP_PROPOSER_WRITES) ------------------------------------------------------------------------------
def proposer_doc(**over) -> bytes:
    doc = json.loads(loop_wiring_harness_json())
    doc.update(over)
    return json.dumps(doc).encode()


def loop_wiring_harness_json() -> str:
    from loop_wiring_harness import PROPOSER_JSON
    return PROPOSER_JSON.decode()


@pytest.mark.parametrize("over", [
    {"allowed_tools": ["Read", "Glob", "Grep", "Write(harness/**)", "Edit(harness/**)", "Bash"]},
    {"allowed_tools": ["Read", "Write(harness/**)", "Edit(harness/**)", "Write(notes.md)"]},
    {"allowed_tools": ["Read", "Write(harness/**)"]},
    {"allowed_tools": ["Read", "Write(harness/**)", "Edit(harness/**)", "mcp__x__y"]},
    {"allowed_tools": ["Read", "Write(harness/**)", "Edit(harness/**)", "WebFetch"]},
    {"permission_mode": "acceptEdits"},
    {"report_path": "harness/report.md"},
    {"models": ["claude-unknown-9"]},
])
def test_the_proposer_template_may_only_read_and_write_harness(over):
    with pytest.raises(launcher.TemplateError):
        launcher.parse_template(proposer_doc(**over), "loop-proposer")


def test_the_proposer_template_needs_its_deny_rules():
    doc = json.loads(loop_wiring_harness_json())
    for rule in ("Read(**/immutable/**)", "Write(driver.md)", "Agent", "Read(.git/**)"):
        rules = [r for r in doc["disallowed_tools"] if r != rule]
        with pytest.raises(launcher.TemplateError):
            launcher.parse_template(proposer_doc(disallowed_tools=rules), "loop-proposer")
    assert launcher.parse_template(proposer_doc(), "loop-proposer").version


def proposer_argv(wt, allowed=None, disallowed=None):
    doc = json.loads(loop_wiring_harness_json())
    allowed = (*doc["allowed_tools"], *loop_wiring.worktree_read_rules(wt)) if allowed is None else allowed
    return launcher.build_argv(str(CLI[0]), session_id="00000000-0000-4000-8000-000000000009", resume=None,
                               mode="dontAsk", model="sonnet", max_turns=3, allowed=allowed,
                               disallowed=tuple(doc["disallowed_tools"]) + tuple(disallowed or ()), pipeline=True)


def test_the_proposer_argv_is_checked_again(tmp_path):
    wt = tmp_path / "wt"
    loop_wiring.check_proposer_argv(proposer_argv(wt), wt)  # the real shape passes
    argv = launcher.build_argv(str(CLI[0]), session_id="00000000-0000-4000-8000-000000000009", resume=None,
                               mode="dontAsk", model="sonnet", max_turns=3,
                               allowed=("Write(harness/**)", "Edit(harness/**)", *loop_wiring.worktree_read_rules(wt)),
                               disallowed=(), pipeline=True)
    with pytest.raises(launcher.LaunchError):  # no write deny rules for immutable/ and the rest
        loop_wiring.check_proposer_argv(argv, wt)
    writes = ("Write(harness/**)", "Edit(harness/**)")
    other = loop_wiring.worktree_read_rules(tmp_path / "elsewhere")
    lower = loop_wiring.worktree_spec(wt)
    upper = lower.replace("//" + lower[2], "//" + lower[2].upper() + ":", 1)
    for reads in ((), ("Read", "Glob", "Grep"), ("Read", *loop_wiring.worktree_read_rules(wt)), other,
                  (f"Read({upper})", f"Glob({upper})", f"Grep({upper})"), ("Read(./**)", "Glob(./**)", "Grep(./**)"),
                  loop_wiring.worktree_read_rules(wt)[:2], (*loop_wiring.worktree_read_rules(wt), "Read(//**)"),
                  (*loop_wiring.worktree_read_rules(wt), "TodoWrite")):  # an extra allow of any kind
        with pytest.raises(launcher.LaunchError) as refused:
            loop_wiring.check_proposer_argv(proposer_argv(wt, allowed=(*writes, *reads)), wt)
        assert refused.value.error == "proposer reads", reads


def test_the_proposer_template_is_hidden_from_and_refused_by_the_launch_dialog(tmp_path):
    h = LH(tmp_path)
    with pytest.raises(launcher.LaunchError):
        h.launcher._prepare({"template_id": "loop-proposer", "repo": h.repo_id, "model": "sonnet", "params": {}})
    options = h.launcher._options({"repo": h.repo_id})
    assert all(t["id"] != "loop-proposer" for t in options["templates"])


def test_a_proposer_change_outside_harness_is_turned_down_and_its_snapshot_skips_claude_and_notes(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, propose=add_rule("sub", "mul", extra={"loop.json": "{}", ".claude/x.json": "{}",
                                                          "mc-loop-notes/extra.txt": "x"}),
            until=lambda: h.run(run_id).stopped())
    run = h.run(run_id)
    v2 = run.runner._version(2)
    assert v2["status"] == "turned_down" and v2["gate"]["gate"] == "scope"
    names = git(h.loop, "show", "--name-only", "--format=", v2["commit"]).split()
    assert "loop.json" in names and not any(n.startswith((".claude", "mc-loop-notes")) for n in names)


def test_a_grader_tamper_is_turned_down(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)

    def tamper(h_, spawned):  # a write outside harness/ (and one into the excluded immutable/, which never lands)
        add_rule("sub", "mul", extra={"outside.py": "print('x')\n", "immutable/task.py": "print('x')\n"})(h_, spawned)
    h.drive(run_id, propose=tamper, until=lambda: h.run(run_id).stopped())
    v2 = h.run(run_id).runner._version(2)
    assert v2["status"] == "turned_down" and v2["gate"]["gate"] in ("scope", "tamper")
    assert any(e["data"]["gate"] in ("scope", "tamper") for e in events_of(h, "harness.rejected"))
    # the sparse worktree keeps the write to immutable/ out of the candidate's commit (git add skips it): the pin's blob
    pin = h.run(run_id).meta["pin"]
    assert git(h.loop, "rev-parse", f"{v2['commit']}:immutable/task.py") == git(h.loop, "rev-parse", f"{pin}:immutable/task.py")


# --- the marker (item 11) ----------------------------------------------------------------------------------------------------------
def test_the_marker_names_only_a_known_recent_child(tmp_path):
    h = LH(tmp_path)
    run_id, run = started(h)
    h.wiring._start_child(run, propose_cmd(run))
    marker = loop_wiring.make_marker(run_id, 1, "w90.i1.c1.propose")
    assert marker == f"{run_id}:1:w90-i1-c1-propose"
    session = run.children["w90.i1.c1.propose"]["session_id"]
    assert h.wiring.marker_parent(marker, session) == run_id
    for bad in (None, "", "x", f"{run_id}:2:w90-i1-c1-propose", f"{run_id}:1:w91-i1-c1-propose",
                "00000000-0000-4000-8000-000000000000:1:w90-i1-c1-propose", marker + "\n", 5):
        assert h.wiring.marker_parent(bad, session) is None, bad
    # fix round L-d: a proposer's marker files only the session the wiring gave that proposer
    for other in (None, "00000000-0000-4000-8000-0000000000cc", session.upper(), 7):
        assert h.wiring.marker_parent(marker, other) is None, other
    h.wiring._kill_child(run, lr.KillChild("w90.i1.c1.propose", run.children["w90.i1.c1.propose"]["launch_id"]))
    h.wiring._poll(run)
    assert h.wiring.marker_parent(marker, session) == run_id  # late hook posts within the hour still file
    h.clock.advance(loop_wiring.MARKER_TTL_S + 1)
    assert h.wiring.marker_parent(marker, session) is None


def test_an_eval_marker_files_its_model_calls_whatever_their_session(tmp_path):
    h = LH(tmp_path)
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    h.wiring.tick()
    child = next(c for c in h.run(run_id).children.values() if c["role"] == "eval")
    marker = loop_wiring.make_marker(run_id, child["iteration"], child["key"])
    assert h.wiring.marker_parent(marker, "00000000-0000-4000-8000-0000000000dd") == run_id


def test_the_forwarder_adds_a_valid_marker_and_the_ingest_keeps_it():
    from core.agents import hook_forward, hook_ingest
    payload = {"hook_event_name": "Stop", "session_id": "00000000-0000-4000-8000-0000000000aa"}
    good = "11111111-1111-4111-8111-111111111111:3:w7-i3-c1-propose"
    assert hook_forward.slim(payload, env={"MC_LOOP_RUN": good})["mc_loop"] == good
    for bad in ("x y", "a" * 300, "run:1:key:extra", ""):
        assert "mc_loop" not in hook_forward.slim(payload, env={"MC_LOOP_RUN": bad})
    assert "mc_loop" not in hook_forward.slim(payload, env={})
    obs, dropped = hook_ingest.extract({**hook_forward.slim(payload, env={"MC_LOOP_RUN": good})})
    assert obs["mc_loop"] == good and dropped == 0
    obs, dropped = hook_ingest.extract({**payload, "mc_loop": "not a marker"})
    assert "mc_loop" not in obs and dropped == 1


def test_a_marked_session_is_filed_under_the_loop_and_an_unknown_one_is_not():
    from core.agents import hook_ingest
    from core.agents.salt import Salt
    ingest = hook_ingest.HookIngest(Salt.fixed())
    loop_run = "22222222-2222-4222-8222-222222222222"
    seen = []
    ingest.loop_parent = lambda marker, sid: seen.append(sid) or (loop_run if marker == "ok:1:w1-x" else None)
    session = "00000000-0000-4000-8000-0000000000bb"
    run = ingest._run({"session_id": session, "mc_loop": "ok:1:w1-x"})
    assert seen == [session]  # the hook's own session id goes to the lookup (L-d)
    assert run.parent == loop_run and run.link == "loop"
    assert ingest._run({"session_id": session, "mc_loop": "no:1:w1-x"}).parent is None
    assert ingest._run({"session_id": session}).link is None
    ingest.loop_parent = lambda marker, sid: (_ for _ in ()).throw(RuntimeError("boom"))
    assert ingest._run({"session_id": session, "mc_loop": "ok:1:w1-x"}).parent is None  # a failing lookup files nothing


def test_loop_sessions_never_reach_needs_you_your_turn_or_the_count():
    from datetime import datetime, timezone
    from core.agents import api, projections as pj, schema
    loop_run, child, sub, plain = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-000000000000" for n in "3456")
    ts = "2026-11-22T10:00:00.000Z"

    def status(run_id, parent=None, link=None, waiting="input needed"):
        return schema.build_event("run.status", agent_kind="claude-code", native_key=f"{run_id}:s", ts=ts,
                                  observed_ts=ts, run_id=run_id, data={"status": "waiting_input",
                                                                       "waiting_for": waiting},
                                  source_kind="claude.hook", adapter_version="1.0.0", parent_run_id=parent,
                                  root_run_id=parent or run_id, link=link)
    rows = pj.StatusTracker().feed([status(child, loop_run, "loop"), status(sub, child, "subagent"),
                                    status(plain)]).snapshot(datetime(2026, 11, 22, 10, 1, tzinfo=timezone.utc))
    assert {i["run_id"] for i in pj.needs_attention(rows)} >= {child, plain}
    assert pj.loop_family(rows) == {child, sub}
    kept = api._attention_rows(api._State(), rows)
    assert {i["run_id"] for i in pj.needs_attention(kept)} == {plain}


def test_cards_waiting_counts_loops_whose_newest_card_is_pending():
    from core.agents import api
    state = api._State()
    launcher_src, client_src = {"kind": "launcher", "auth": "internal"}, {"kind": "script.client"}
    api.c5b_feed_card(state, "a", {"card": 1, "version": 2, "status": "pending"}, launcher_src)
    api.c5b_feed_card(state, "b", {"card": 1, "version": 2, "status": "pending"}, launcher_src)
    api.c5b_feed_card(state, "b", {"card": 1, "version": 2, "status": "approved"}, launcher_src)
    api.c5b_feed_card(state, "c", {"card": 1, "version": 2, "status": "pending"}, client_src)  # never counted
    api.c5b_feed_card(state, "b", {"card": 1, "version": 2, "status": "pending"}, launcher_src)  # late: older rank
    assert api.cards_waiting(state) == 1


# --- odds and ends ---------------------------------------------------------------------------------------------------------------
def test_hidden_test_leftovers_are_swept_by_name_only(tmp_path):
    (tmp_path / "mc-loop-hidden-abc").mkdir()
    (tmp_path / "mc-loop-hidden-abc" / "x.txt").write_text("x")
    (tmp_path / "mc-loop-hidden-f.txt").write_text("x")
    (tmp_path / "keep-me").mkdir()
    assert loop_wiring.sweep_hidden([tmp_path, tmp_path / "missing"]) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep-me"]


def test_loop_state_survives_a_restart_strictly(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    doc = state_doc(h)["loops"]
    assert doc["format"] == 1 and doc["pins"] == {h.repo_id: h.head()} and len(doc["runs"]) == 1
    h2 = restart(h)
    assert run_id in h2.wiring.runs and h2.wiring.pins == {h.repo_id: h.head()}
    broken = dict(doc["runs"][0], extra=1)
    w = loop_wiring.LoopWiring(h2.launcher)
    w.load({**doc, "runs": [broken]})
    assert not w.runs  # a record that does not load is left out


def test_choice_info_and_the_job_of_a_run(tmp_path):
    from core.agents import api
    view = api._c1a_param_view({"name": "commit", "type": "commit", "choices": ["a" * 40],
                                "choice_info": [{"commit": "a" * 40, "age_s": 30, "subject": "Fix it"}]})
    assert view["choice_info"] == [{"commit": "a" * 40, "age_s": 30, "subject": "Fix it"}]
    bad = api._c1a_param_view({"name": "commit", "type": "commit", "choices": ["a" * 40],
                               "choice_info": [{"commit": "b" * 40, "age_s": 30, "subject": "x\ty"}]})
    assert bad["choice_info"] == [{"commit": "a" * 40, "age_s": None, "subject": None}]
    h = LH(tmp_path)
    info = h.launcher._commit_info(h.loop, [h.head()], "off")
    assert info[0]["commit"] == h.head() and info[0]["subject"] and isinstance(info[0]["age_s"], int)
    assert h.launcher._commit_info(h.loop, [h.head()], "semi")[0]["subject"] is None


# --- the review's findings (M2, M3, L1, L3) -----------------------------------------------------------------------------------------
class Crash(Exception):
    pass


def leftover_mirror_target(h: LH, run_id: str) -> None:
    """5.2 D3: an approval moves no ref now. A state file a 5.1 collector saved between its decision and its ref move
    (review M2) still holds mirror_target: written here into the saved state as that collector left it."""
    doc = state_doc(h)
    saved = next(r for r in doc["loops"]["runs"] if r["run_id"] == run_id)
    saved["mirror_target"] = h.run(run_id).runner._version(2)["commit"]
    h.launcher.close()
    (h.store_dir / launcher.LAUNCH_DIR / launcher.STATE_FILE).write_text(json.dumps(doc), encoding="utf-8")


def test_a_crash_between_the_saved_decision_and_the_ref_move_is_mended_at_the_restart(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    h.decide(run_id)
    assert active_ref(h) is None  # 5.2 D3: the approval moved nothing
    leftover_mirror_target(h, run_id)
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    run = h2.run(run_id)
    assert active_ref(h2) == run.runner._version(2)["commit"] and run.meta["ref_mirror"] == "ok"
    assert "mirror_target" not in run.meta


def test_a_ref_moved_elsewhere_during_the_crash_is_reported_not_overwritten(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    h.decide(run_id)
    leftover_mirror_target(h, run_id)
    other = h.head()
    git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, other)
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    assert active_ref(h2) == other and h2.run(run_id).meta["ref_mirror"] == "differs"


def test_a_proposer_template_changed_mid_loop_never_runs(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=2)
    doc = json.loads(PROPOSER_JSON)
    doc["max_turns"] = 39
    commit(h.dash, {"pipeline-templates/loop-proposer.json": json.dumps(doc, indent=2)})
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    assert proposer_spawns(h) == [] and h.wiring.counts["template_changed"] >= 1
    assert h.run(run_id).runner.s["active"] == 1


def test_a_worktree_no_rule_can_hold_fails_the_spawn_closed(tmp_path):
    for bad in (tmp_path / "caf\u00e9", tmp_path / ("x" * 220), tmp_path / "a(b)", tmp_path / "a*b"):
        with pytest.raises(loop_wiring.loops.LoopError):
            loop_wiring.worktree_read_rules(bad)
    with pytest.raises(loop_wiring.loops.LoopError):
        loop_wiring.worktree_spec(r"\\server\share\wt")  # not a plain local path


def test_the_worktree_read_rules_use_only_the_probed_form():
    rules = loop_wiring.worktree_read_rules(r"C:\Users\someone\AppData\Local\MissionControl\worktrees\h-1\loop-1")
    assert rules == ("Read(//c/Users/someone/AppData/Local/MissionControl/worktrees/h-1/loop-1/**)",
                     "Glob(//c/Users/someone/AppData/Local/MissionControl/worktrees/h-1/loop-1/**)",
                     "Grep(//c/Users/someone/AppData/Local/MissionControl/worktrees/h-1/loop-1/**)")
    assert not any("C:" in r or "./" in r for r in rules)
    assert loop_wiring.worktree_read_rules(r"D:\wt\x\..\y") == tuple(f"{t}(//d/wt/y/**)" for t in ("Read", "Glob", "Grep"))


def test_the_runtime_denies_are_c4s_only():
    from core.agents import loops
    assert loop_wiring.runtime_denies(Path(r"C:\l\loop"), Path(r"C:\s\store")) == list(
        dict.fromkeys(loops.proposer_denies(Path(r"C:\l\loop"), Path(r"C:\s\store"))))


def test_an_argv_too_long_for_windows_fails_closed(tmp_path):
    wt = tmp_path / "wt"
    many = tuple(f"Read(//**/f{i:05d}-{'x' * 60}/**)" for i in range(600))
    argv = proposer_argv(wt, disallowed=many)
    with pytest.raises(launcher.LaunchError) as long:
        loop_wiring.check_proposer_argv(argv, wt)
    assert long.value.error == "argv too long" and "too long for Windows" in long.value.answer()[1]["message"]


def test_a_stop_hands_every_kill_end_back_and_runs_what_follows(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id, propose=idle_proposer, until=lambda: bool(proposer_spawns(h)))
    h.wiring.stop({"run_id": run_id})
    run = h.run(run_id)
    assert run.stopped() and events_of(h, "loop.stopped")
    h.clock.advance(1)
    h.wiring.tick()  # the killed proposer's end (contract 2: it comes when its job is gone)
    assert all(c["status"] == "ended" for c in run.children.values()) and run.busy() == 0
    assert len(proposer_spawns(h)) == 1  # nothing new started after the stop


# --- the fix round (H1 template, M-b, L-b, L-c, L-f, the cap) ----------------------------------------------------------------------
def test_the_proposer_template_may_not_allow_any_read():
    for reads in (["Read"], ["Glob"], ["Grep(**)"], ["Read(harness/**)"], ["Read(//c/x/**)"]):
        with pytest.raises(launcher.TemplateError) as refused:
            launcher.parse_template(proposer_doc(allowed_tools=["Write(harness/**)", "Edit(harness/**)", *reads]),
                                    "loop-proposer")
        assert "no read allow" in str(refused.value), reads


def test_only_the_loop_proposer_may_carry_more_than_32_deny_rules():
    doc = json.loads(loop_wiring_harness_json())
    assert 32 < len(doc["disallowed_tools"]) <= 48
    other = {"id": "smoke", "title": "Smoke", "prompt": "hi", "permission_mode": "plan", "models": ["sonnet"],
             "allowed_tools": ["Read"], "disallowed_tools": [f"Read(x{i}/**)" for i in range(33)], "max_turns": 3}
    with pytest.raises(launcher.TemplateError):
        launcher.parse_template(json.dumps(other).encode(), "smoke")
    other["disallowed_tools"] = other["disallowed_tools"][:32]
    assert launcher.parse_template(json.dumps(other).encode(), "smoke").version


def no_result_proposer(h_, spawned):  # ends with no CLI result at all (a crash before its JSON): cost unknown
    h_.jobs.finish(spawned["pid"], None, code=1)


def test_a_proposer_without_a_cli_result_charges_the_estimate_not_zero(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, propose=no_result_proposer, until=lambda: any(
        c["kind"] == "propose" for c in h.run(run_id).runner.s["costs"]))
    entry = next(c for c in h.run(run_id).runner.s["costs"] if c["kind"] == "propose")
    assert entry["actual"] == entry["estimate"] > 0 and entry["sample"] is False


def test_repeated_unknown_cost_failures_reach_the_cost_cap(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=50, cost_cap_usd=1.0, plateau=20)
    h.drive(run_id, propose=no_result_proposer, until=lambda: h.run(run_id).stopped(), ticks=600)
    s = h.run(run_id).runner.s
    assert s["spent"] > 0.25 and s["spent"] <= 1.0 + 1e-9
    assert events_of(h, "loop.stopped")[-1]["data"]["reason"] in ("cost_cap", "crashes")
    assert sum(c["actual"] for c in s["costs"] if c["kind"] == "propose") > 0  # never free


def test_an_eval_that_failed_reports_its_partial_cost_or_unknown(tmp_path):
    out = tmp_path / "e.json"
    assert loop_wiring.partial_cost(out) is None  # no file: unknown
    out.write_text('{"cost_usd": 0.125, "runs": "cut short"}', encoding="utf-8")
    assert loop_wiring.partial_cost(out) == 0.125
    for bad in ('{"cost_usd": -1}', '{"cost_usd": "1"}', '{"cost_usd": true}', "[1]", "not json", '{"cost_usd": 1e9}'):
        out.write_text(bad, encoding="utf-8")
        assert loop_wiring.partial_cost(out) is None, bad
    h = LH(tmp_path / "h")
    _id, run = started(h)
    child = {"key": "w97.i1.c1.practice", "role": "eval", "out": str(out), "killed": False}
    out.write_text('{"cost_usd": 0.2}', encoding="utf-8")
    h.wiring._end_eval(run, child, 1)
    assert child["end"] == {"outcome": "error", "cost": 0.2, "message": ""}
    out.unlink()
    h.wiring._end_eval(run, child, 1)
    assert child["end"]["cost"] is None and h.wiring._end_event(run, child).cost_usd is None


def test_a_mirror_target_that_is_not_the_active_versions_commit_is_reported_not_moved(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    h.decide(run_id)
    doc = state_doc(h)
    saved = next(r for r in doc["loops"]["runs"] if r["run_id"] == run_id)
    for bad in (saved["pin"], "not a commit"):
        saved["mirror_target"] = bad
        path = h.store_dir / launcher.LAUNCH_DIR / launcher.STATE_FILE
        path.write_text(json.dumps(doc), encoding="utf-8")
        h2 = restart(h)
        assert active_ref(h2) is None and h2.run(run_id).meta["ref_mirror"] == "differs", bad
        h2.launcher.close()
        h = LH(h.tmp, jobs=h.jobs, clock=h.clock, start=False)


def test_each_eval_launch_has_its_own_export_and_output_folders(tmp_path):
    h = LH(tmp_path)
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    h.wiring.tick()
    child = next(c for c in h.run(run_id).children.values() if c["role"] == "eval")
    folder = h.wiring._dir(h.run(run_id))
    assert Path(child["out"]).parent == folder / "out" / child["launch_id"]
    assert (folder / "exports" / child["launch_id"] / "data").is_dir()
    h.wiring._cleanup_child(h.run(run_id), child)
    assert not (folder / "exports" / child["launch_id"]).exists() and not (folder / "out" / child["launch_id"]).exists()


def test_harness_accepted_is_emitted_and_an_approval_moves_no_ref(tmp_path):
    """5.2 D3: the approval emits harness.accepted (the version is approved) and never runs an update-ref; the ref
    moves only with a signed go-live, after its lineage line."""
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    real, seen = h.wiring.loop_git, []

    def watching(cwd, args, **kw):
        if "update-ref" in args and loop_wiring.ACTIVE_REF in args:
            seen.append([e["type"] for e in h.events].count("harness.accepted"))
        return real(cwd, args, **kw)
    h.wiring.loop_git = watching
    h.decide(run_id)
    assert seen == [] and active_ref(h) is None
    assert [e["type"] for e in h.events].count("harness.accepted") == 1
    h.settle(run_id)
    h.go_live()
    assert seen == [1] and active_ref(h) == h.run(run_id).runner._version(2)["commit"]


def test_a_crash_between_the_go_live_line_and_the_ref_move_keeps_the_record_and_shows_the_ref_differs(tmp_path):
    """5.2 D3 (M1): the go-live's lineage line is written before the ref moves. A crash in between leaves the version
    live in the record (the truth) and the ref behind: the page says it differs, and nothing moves it on a guess."""
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.drive(run_id)
    h.decide(run_id)
    h.settle(run_id)
    real = h.wiring.loop_git
    h.wiring.loop_git = lambda cwd, args, **kw: (_ for _ in ()).throw(Crash()) if "update-ref" in args else real(cwd, args, **kw)
    with pytest.raises(Crash):
        h.go_live()
    h.wiring.loop_git = real
    assert active_ref(h) is None
    h2 = restart(h)
    view = h2.wiring.promotion_view(h2.repo_id, "semi")
    assert view["active"]["number"] == 2 and view["ref"] == "differs"
    assert active_ref(h2) is None


def overlaps(a: Path, b: Path) -> bool:
    """One folder is the other or inside it (either way round)."""
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def test_an_eval_work_folder_gets_no_hook_settings_and_stays_outside_the_export_and_the_harness(tmp_path):
    """C9: b53f5ec wrote the A5 entries into `work/.claude/settings.json`, but a live check showed the CLI runs no project
    hooks in the grader's `-p` calls, so the file went (their rows are filed by process ancestry: test_loop_process_filing_c9).
    `work` is still made empty for each eval, outside the export and the harness (the grader's check_cwd), and the eval
    still carries the loop marker."""
    h = LH(tmp_path)
    seen = []

    def look(argv, env):
        if argv[0] == str(CLI[0]):
            return  # a proposer (its worktree's own settings are checked above)
        out = Path(argv[argv.index("--out") + 1])
        work, exports = out.parents[2] / "work", out.parents[2] / "exports"
        harness = Path(argv[argv.index("--harness") + 1])
        seen.append({"left": sorted(p.name for p in work.iterdir()), "marker": env.get(loop_wiring.MARKER_ENV),
                     "inside": any(overlaps(work, other) for other in (harness, exports))})
        (work / "left-behind").write_text("x", encoding="utf-8")  # the next eval must not see what this one left

    h.jobs.on_spawn = look
    run_id = h.start_loop()
    h.drive(run_id, propose=idle_proposer, until=lambda: len(seen) >= 3)
    assert len(seen) >= 3  # the setup's three evals: practice, check (K re-runs), unseen
    assert all(s["left"] == [] for s in seen), seen  # no .claude folder, and fresh each time
    assert not any(s["inside"] for s in seen)
    assert all(s["marker"] and s["marker"].startswith(run_id + ":") for s in seen)


def test_the_loops_row_carries_its_loop_repos_project_like_any_script_run(tmp_path):
    """C9 (planner): the loop run's run.started names the loop repo's project (the salted hash of its folder's project
    key, exactly launcher._repo_project's), so the Agents page shows the row under that repo, not "No project"."""
    from core.agents import projects
    h = LH(tmp_path)
    run_id, run = started(h)
    ev = next(e for e in events_of(h, "run.started") if e["run_id"] == run_id)
    want = SALT_OF.hash(projects.project_key(run.meta["repo_path"]))
    assert want is not None and ev["data"]["project_label"] == want
    assert projects.project_hash_of(run.meta["repo_path"], SALT_OF.hash) == want  # the launcher's rule (SG helper)
    text = json.dumps(ev)
    assert json.dumps(run.meta["repo_path"])[1:-1] not in text  # the path itself is never stored (escaped as stored)
