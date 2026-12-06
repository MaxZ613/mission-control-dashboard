"""Stage 5.1 S5 start-from (docs/briefs/s5-start-from.md): the loop setup's "Start from" (the approved version's rules on
the pin, as a run-scoped start commit, or the pin as is) and the pin labels (what a commit's rules and grader are).

Real git on temp repositories only (tests/loop_wiring_harness.py); no real claude: proposers are played by the test and
the eval children run the template's fake model.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

import children
from core.agents import api as agents_api, launcher, loop_wiring, loops
from loop_wiring_harness import LH, add_rule, commit, git, idle_proposer, state_doc

pytestmark = pytest.mark.timeout(240)
SECRET = "PL" "ANTEDRULESECRET7c41"


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- helpers ----------------------------------------------------------------------------------------------------------------
def export_hash(h: LH, commit_: str) -> str:
    with loops.export_harness(h.wiring.loop_git, h.loop, commit_, h.tmp / "exports") as exported:
        return exported.tree_hash


def side_commit(h: LH, files: dict, message: str = "approved rules") -> str:
    """A commit on a side branch (main and its working tree are put back as they were)."""
    git(h.loop, "checkout", "-q", "-b", f"side-{len(files)}-{message[:3].replace(' ', '')}")
    made = commit(h.loop, files, message)
    git(h.loop, "checkout", "-q", "main")
    return made


def fake_approved(h: LH, number: int = 3, files: dict | None = None) -> str:
    """An approved version without running a loop: a side commit with other rules, made live in the record (5.2 D3: the
    record, not the ref, says which version is active) with the mc-loop/active ref on it, and the wiring's known
    versions (the original start as v1 and it as `number`), as the state holds them after a go-live."""
    base = h.head()
    approved = side_commit(h, files or {"harness/skills/sub.md": f"rule: sub\n{SECRET}\n"})
    git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, approved)
    h.record_live(approved, export_hash(h, approved))
    h.wiring.versions[h.repo_id] = [{"number": 1, "commit": base, "tree_hash": export_hash(h, base)},
                                    {"number": number, "commit": approved, "tree_hash": export_hash(h, approved)}]
    return approved


def start_refs(h: LH) -> list[str]:
    out = git(h.loop, "for-each-ref", "--format=%(refname)", "refs/heads/mc-loop/")
    return [r for r in out.split("\n") if r.endswith("/start")]


def where(h: LH) -> dict:
    """main, HEAD, the index and the working tree, as bytes and names (what a start must never touch)."""
    return {"main": git(h.loop, "rev-parse", "refs/heads/main"), "head": git(h.loop, "symbolic-ref", "HEAD"),
            "head_commit": git(h.loop, "rev-parse", "HEAD"), "status": git(h.loop, "status", "--porcelain"),
            "index": hashlib.sha256((h.loop / ".git" / "index").read_bytes()).hexdigest(),
            "files": sorted((str(p.relative_to(h.loop)), p.read_bytes()) for p in h.loop.rglob("*")
                            if p.is_file() and ".git" not in p.parts)}


def prepared_and_committed(h: LH, **over) -> tuple[dict, str]:
    prepared = h.wiring.prepare(h.body(**over))
    done = h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                            "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})
    return prepared, done["run_id"]


def lines_of(prepared: dict) -> list[str]:
    return prepared["summary"].split("\n")


def tree_entries(h: LH, commit_: str) -> dict[str, str]:
    out = git(h.loop, "ls-tree", "--full-tree", commit_)
    return {line.split("\t", 1)[1]: line.split("\t", 1)[0] for line in out.split("\n") if line}


def restart(h: LH) -> LH:
    h.launcher.close()
    return LH(h.tmp, jobs=h.jobs, clock=h.clock)


# --- the default ------------------------------------------------------------------------------------------------------------
def test_the_default_start_is_the_approved_version_when_its_rules_differ_from_the_pins(tmp_path):
    h = LH(tmp_path)
    pin = h.head()
    approved = fake_approved(h)
    options = h.wiring.options({"privacy": "off"})
    assert options["repos"][0]["approved"] == {"commit": approved, "version": 3, "unseen": None}
    answer = h.wiring.pin({"repo": h.repo_id, "privacy": "off"})
    assert answer["approved"] == {"commit": approved, "version": 3, "unseen": None}
    assert answer["commit"] == pin and answer["start_default"] == "approved"
    by_commit = {c["commit"]: c for c in answer["commits"]}
    assert by_commit[pin]["same_as_approved"] is False and by_commit[approved]["same_as_approved"] is True
    prepared = h.wiring.prepare(h.body())  # no start: the default
    lines = lines_of(prepared)
    assert f"Start from: approved version 3 (its rules on grader pin {pin[:7]})" in lines
    start = next(x for x in lines if x.startswith("Start version: "))
    assert start.startswith("Start version: 3 at commit ") and pin not in start and approved not in start
    assert start_refs(h) == []  # nothing is on a ref before Hello


def test_the_default_start_is_the_pin_without_an_approved_version(tmp_path):
    h = LH(tmp_path)
    pin = h.head()
    assert h.wiring.options({"privacy": "off"})["repos"][0]["approved"] is None
    answer = h.wiring.pin({"repo": h.repo_id})
    assert answer["approved"] is None and answer["start_default"] == "pin"
    assert all(c["same_as_approved"] is None for c in answer["commits"])
    prepared, run_id = prepared_and_committed(h)
    lines = lines_of(prepared)
    assert f"Start version: 1 at commit {pin}" in lines
    assert "Start from: the pinned commit as is (rules: new)" in lines  # nothing recorded yet for this repo
    run = h.run(run_id)
    assert run.runner.s["run"]["start"]["commit"] == pin and "start_ref" not in run.meta and start_refs(h) == []
    h.wiring.stop({"run_id": run_id})
    again = lines_of(h.wiring.prepare(h.body()))  # the first start version is now the original rules
    assert "Start from: the pinned commit as is (rules: original)" in again and f"Start version: 1 at commit {pin}" in again
    # an approved version is asked for, but there is none: refused, nothing pending
    with pytest.raises(launcher.LaunchError) as none:
        h.wiring.prepare(h.body(start="approved"))
    assert none.value.status == 409 and none.value.error == "no approved version"


def test_a_main_commit_holding_the_approved_rules_starts_as_is_and_keeps_the_version_number(tmp_path):
    """The shape of 5d4eaf4: the approved v3's harness/ committed onto main. Its rules equal the approved version's, so the
    default is the pin as is, and the start number comes from the tree hash (v3 stays v3), not from the commit."""
    h = LH(tmp_path)
    rules = {"harness/skills/sub.md": "rule: sub\n"}
    approved = fake_approved(h, files=rules)
    pin = commit(h.loop, rules, "v3's rules on main")
    assert pin != approved
    answer = h.wiring.pin({"repo": h.repo_id, "privacy": "off"})
    assert answer["commit"] == pin and answer["start_default"] == "pin"
    assert next(c for c in answer["commits"] if c["commit"] == pin)["same_as_approved"] is True
    for start in (None, "pin", "approved"):  # asking for the approved rules on a pin that has them: the pin as is
        over = {} if start is None else {"start": start}
        lines = lines_of(h.wiring.prepare(h.body(**over)))
        assert f"Start version: 3 at commit {pin}" in lines, start
        assert "Start from: the pinned commit as is (rules: approved version 3)" in lines, start
    _prepared, run_id = prepared_and_committed(h)
    run = h.run(run_id)
    assert run.runner.s["run"]["start"] == {"number": 3, "commit": pin, "tree_hash": export_hash(h, approved)}
    assert run.runner.s["next_number"] == 4 and start_refs(h) == []
    assert [v["number"] for v in h.wiring.versions[h.repo_id]] == [1, 3]  # one entry per number


def test_the_pinned_commit_as_is_when_chosen_over_an_approved_version(tmp_path):
    h = LH(tmp_path)
    pin = h.head()
    fake_approved(h)
    prepared, run_id = prepared_and_committed(h, start="pin")
    lines = lines_of(prepared)
    assert f"Start version: 1 at commit {pin}" in lines  # the original rules: v1, by tree hash
    assert "Start from: the pinned commit as is (rules: original)" in lines
    run = h.run(run_id)
    assert run.runner.s["run"]["start"]["commit"] == pin and run.meta["pin"] == pin
    assert "start_ref" not in run.meta and start_refs(h) == []


# --- the start commit -------------------------------------------------------------------------------------------------------
def test_the_start_commit_is_the_pin_with_the_approved_harness_on_a_run_ref_and_touches_nothing_else(tmp_path):
    h = LH(tmp_path, loop_files={"notes.txt": "kept\n"})
    pin = h.head()
    approved = fake_approved(h)
    before = where(h)
    prepared, run_id = prepared_and_committed(h)
    after = where(h)
    assert after == before  # main, HEAD, the index and the working tree: unchanged
    run = h.run(run_id)
    start = run.runner.s["run"]["start"]
    made = start["commit"]
    ref = f"refs/heads/mc-loop/{run_id}/start"
    assert start_refs(h) == [ref] and git(h.loop, "rev-parse", ref) == made
    assert run.meta["start_ref"] == ref and run.meta["start_commit"] == made
    assert run.meta["pin"] == pin and run.meta["pin_hash"] == loops.grader_hash_at(h.wiring.loop_git, h.loop, pin,
                                                                                    tmp_path / "g")
    # its tree: the pin's, with harness/ swapped for the approved version's tree object
    pins, starts = tree_entries(h, pin), tree_entries(h, made)
    assert set(pins) == set(starts) and {k for k in pins if pins[k] != starts[k]} == {"harness"}
    assert starts["harness"].split()[2] == git(h.loop, "rev-parse", f"{approved}:harness")
    assert git(h.loop, "rev-parse", f"{made}^@") == pin  # one parent: the pin
    assert git(h.loop, "log", "-1", "--format=%s|%an|%ae", made) == \
        f"Mission Control: loop start (pin {pin[:7]}, rules from version 3)|Mission Control|" \
        "mission-control@localhost.invalid"
    assert loops.grader_hash_at(h.wiring.loop_git, h.loop, made, tmp_path / "g") == run.meta["pin_hash"]
    assert start == {"number": 3, "commit": made, "tree_hash": export_hash(h, approved)}
    assert f"Start version: 3 at commit {made}" in lines_of(prepared)
    assert git(h.loop, "rev-parse", loop_wiring.ACTIVE_REF) == approved  # the active ref is left alone
    # the run uses the start commit as version 1's commit: the first proposer works from it
    seen = {}

    def look(h_, spawned):
        seen["base"] = git(Path(spawned["cwd"]), "rev-parse", "HEAD")
        add_rule("mul")(h_, spawned)
    h.drive(run_id, propose=look, until=lambda: "base" in seen)
    assert seen["base"] == made and where(h)["main"] == before["main"]
    assert run.runner.s["versions"]["3"]["scores"]["dev"] is not None  # its setup evals ran from the start commit


def test_a_start_is_refused_when_the_approved_rules_cannot_be_exported(tmp_path):
    h = LH(tmp_path)
    base = h.head()
    # an approved tip whose harness/ holds a link (git keeps it; the export refuses it), made with plumbing only
    blob = children.run(["git", "hash-object", "-w", "--stdin"], cwd=h.loop, input=b"target", capture_output=True,
                        check=True, timeout=8).stdout.decode().strip()
    harness = git(h.loop, "rev-parse", f"{base}:harness")
    listed = git(h.loop, "ls-tree", harness) + f"\n120000 blob {blob}\tlink\n"
    sub = children.run(["git", "mktree"], cwd=h.loop, input=listed.encode(), capture_output=True, check=True,
                       timeout=8).stdout.decode().strip()
    top = "\n".join(line if not line.endswith("\tharness") else f"040000 tree {sub}\tharness"
                    for line in git(h.loop, "ls-tree", base).split("\n")) + "\n"
    tree = children.run(["git", "mktree"], cwd=h.loop, input=top.encode(), capture_output=True, check=True,
                        timeout=8).stdout.decode().strip()
    tip = git(h.loop, "commit-tree", tree, "-p", base, "-m", "linked rules")
    git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, tip)
    h.record_live(tip, None)  # 5.2 D3: live in the record (its rules have no hash: the export refuses them)
    # fix round L3: its rules have no version hash (the export would refuse them), so they are never the default
    answer = h.wiring.pin({"repo": h.repo_id})
    assert answer["approved"]["commit"] == tip and answer["start_default"] == "pin"
    assert f"Start version: 1 at commit {base}" in lines_of(h.wiring.prepare(h.body()))
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.prepare(h.body(start="approved"))
    assert refused.value.status == 409 and refused.value.error == "harness refused"
    assert refused.value.message.startswith("The approved version's rules could not be exported: ")
    assert refused.value.message.endswith("Nothing was started.") and "link" in refused.value.message
    assert len(h.wiring._pending) == 1 and not h.wiring.runs and start_refs(h) == []  # (the default's prepare only)
    # the pin as is still prepares
    assert f"Start version: 1 at commit {base}" in lines_of(h.wiring.prepare(h.body(start="pin")))


def test_a_start_is_refused_when_its_grader_hash_would_differ(tmp_path, monkeypatch):
    h = LH(tmp_path)
    fake_approved(h)
    real = loops.grader_hash_at
    asked = []

    def other(git_, repo, commit_, work):
        asked.append(commit_)
        return "0" * 64 if commit_ != h.head() else real(git_, repo, commit_, work)
    monkeypatch.setattr(loops, "grader_hash_at", other)
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.prepare(h.body())
    assert refused.value.status == 409 and refused.value.error == "grader refused"
    assert refused.value.message == "The start commit's grader would differ from the pin's. Nothing was started."
    assert asked and asked[-1] != h.head()  # the start commit's own grader was checked
    assert not h.wiring._pending and not h.wiring.runs and start_refs(h) == []

    def broken(git_, repo, commit_, work):
        raise loops.ExportError("git could not list the commit's tree.")
    monkeypatch.setattr(loops, "grader_hash_at", broken)
    with pytest.raises(launcher.LaunchError) as unreadable:
        h.wiring.prepare(h.body())
    assert unreadable.value.error == "grader refused" and start_refs(h) == []


def test_a_start_ref_that_already_exists_is_never_moved_and_the_launch_is_refused(tmp_path):
    h = LH(tmp_path)
    fake_approved(h)
    prepared = h.wiring.prepare(h.body())
    run_id = h.wiring._pending[prepared["launch_id"]].values["run_id"]
    ref = f"refs/heads/mc-loop/{run_id}/start"
    git(h.loop, "update-ref", ref, h.head())  # someone made it meanwhile
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                         "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})
    assert refused.value.error == "start refused" and refused.value.message == loop_wiring.NO_START
    assert git(h.loop, "rev-parse", ref) == h.head() and not h.wiring.runs


@pytest.mark.parametrize("value", ["both", "", "APPROVED", 1, True, None, ["pin"]])
def test_the_start_field_takes_only_its_closed_values(tmp_path, value):
    h = LH(tmp_path)  # (null is not "missing": refused like any value outside the two)
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.prepare(h.body(start=value))
    assert refused.value.status == 400 and refused.value.error == "invalid request"


def test_the_server_forwards_start_and_nothing_else_new():
    base = {"repo": "h:0123456789abcdef", "pin": "a" * 40, "iterations": 1, "best_of": 1, "cost_cap_usd": 5.0,
            "plateau": 2, "models": {"proposer": "sonnet", "eval": "haiku"}}
    assert agents_api.loop_request("prepare", {**base, "start": "approved"}) is not None
    assert agents_api.loop_request("prepare", base) is not None
    assert agents_api.loop_request("prepare", {**base, "start_from": "approved"}) is None


# --- restart and adoption ---------------------------------------------------------------------------------------------------
def test_a_restart_rechecks_the_start_ref_and_stops_the_loop_when_it_moved(tmp_path):
    h = LH(tmp_path)
    fake_approved(h)
    _prepared, run_id = prepared_and_committed(h)
    saved = next(r for r in state_doc(h)["loops"]["runs"] if r["run_id"] == run_id)
    made = saved["start_commit"]
    assert saved["start_ref"] == f"refs/heads/mc-loop/{run_id}/start"
    h2 = restart(h)  # the ref still points at the recorded commit: the loop goes on
    run = h2.run(run_id)
    assert not run.stopped() and run.meta.get("start_ref_state") is None and h2.wiring.counts["start_ref_differs"] == 0
    git(h2.loop, "update-ref", saved["start_ref"], h2.head())  # moved while the collector was down
    h3 = restart(h2)
    run = h3.run(run_id)
    assert run.stopped() and run.meta["start_ref_state"] == "differs" and run.meta["alert"] is True
    assert h3.wiring.counts["start_ref_differs"] == 1
    ended = [e for e in h3.events if e["type"] == "run.ended" and e["run_id"] == run_id]
    assert len(ended) == 1 and ended[0]["data"]["outcome"] == "fail"
    assert git(h3.loop, "rev-parse", saved["start_ref"]) == h3.head()  # reported, never moved back
    assert made != h3.head()


def start_rev_parse_fails(real, code=126, refusal=None):
    """The loop git runner, except that reading a run's start ref fails as git sometimes does (a timeout: 126; a lock or
    a refused repo config: other codes, or the runner's refusal)."""
    def flaky(cwd, args, **kw):
        if "rev-parse" in args and any(str(a).endswith("/start") for a in args):
            return loops.LoopGitResult(code, b"", True, refusal)
        return real(cwd, args, **kw)
    return flaky


@pytest.mark.parametrize("code,refusal", [(126, None), (128, None), (125, "the repo's own git settings run programs")])
def test_a_git_hiccup_at_restart_never_stops_the_loop_and_is_checked_again(tmp_path, code, refusal):
    h = LH(tmp_path)
    fake_approved(h)
    _prepared, run_id = prepared_and_committed(h)
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock, start=False)
    real = h2.wiring.loop_git
    h2.wiring.loop_git = start_rev_parse_fails(real, code, refusal)
    h2.launcher.start()
    run = h2.run(run_id)
    assert not run.stopped() and run.meta["start_ref_state"] == "unchecked" and run.meta["alert"] is False
    assert h2.wiring.counts["start_ref_unchecked"] == 1 and h2.wiring.counts["start_ref_differs"] == 0
    h2.wiring.tick()  # still failing: still running, still unchecked
    assert not run.stopped() and run.meta["start_ref_state"] == "unchecked"
    assert h2.wiring.counts["start_ref_unchecked"] == 2
    h2.wiring.loop_git = real
    h2.wiring.tick()  # git answers again: the ref is the recorded commit, so the check is done
    assert not run.stopped() and "start_ref_state" not in run.meta and h2.wiring.counts["start_ref_differs"] == 0
    assert not [e for e in h2.events if e["type"] == "run.ended" and e["run_id"] == run_id]


def test_an_unchecked_start_ref_that_turns_out_moved_stops_the_loop_on_the_next_tick(tmp_path):
    h = LH(tmp_path)
    fake_approved(h)
    _prepared, run_id = prepared_and_committed(h)
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock, start=False)
    real = h2.wiring.loop_git
    h2.wiring.loop_git = start_rev_parse_fails(real)
    h2.launcher.start()
    run = h2.run(run_id)
    assert run.meta["start_ref_state"] == "unchecked"
    git(h2.loop, "update-ref", "-d", f"refs/heads/mc-loop/{run_id}/start")
    h2.wiring.loop_git = real
    h2.wiring.tick()
    assert run.stopped() and run.meta["start_ref_state"] == "differs" and run.meta["alert"] is True


def test_a_missing_start_ref_at_restart_stops_the_loop(tmp_path):
    h = LH(tmp_path)
    fake_approved(h)
    _prepared, run_id = prepared_and_committed(h)
    git(h.loop, "update-ref", "-d", f"refs/heads/mc-loop/{run_id}/start")
    h2 = restart(h)
    run = h2.run(run_id)
    assert run.stopped() and run.meta["start_ref_state"] == "differs" and run.meta["alert"] is True
    assert h2.wiring.counts["start_ref_differs"] == 1 and h2.wiring.counts["start_ref_unchecked"] == 0


def test_a_run_that_ends_drops_its_own_start_ref_only(tmp_path):
    h = LH(tmp_path)
    approved = fake_approved(h)
    _prepared, run_id = prepared_and_committed(h)
    ref = f"refs/heads/mc-loop/{run_id}/start"
    others = {r for r in git(h.loop, "for-each-ref", "--format=%(refname)").split("\n") if r != ref}
    calls = []
    real = h.wiring.loop_git

    def recording(cwd, args, **kw):
        calls.append(list(args))
        return real(cwd, args, **kw)
    h.wiring.loop_git = recording
    h.wiring.stop({"run_id": run_id})
    assert start_refs(h) == [] and h.run(run_id).meta["start_ref_state"] == "removed"
    assert set(git(h.loop, "for-each-ref", "--format=%(refname)").split("\n")) == others  # nothing else went
    assert git(h.loop, "rev-parse", loop_wiring.ACTIVE_REF) == approved
    deletes = [a for a in calls if "update-ref" in a]
    assert len(deletes) == 1 and deletes[0][-3:] == ["-d", ref, h.run(run_id).meta["start_commit"]]
    assert "core.hooksPath=" in deletes[0] and "core.fsmonitor=false" in deletes[0]
    # a second run whose ref moved before it ended: the ref is left as it is (update-ref -d checks the recorded oid)
    _prepared, second = prepared_and_committed(h)
    moved = f"refs/heads/mc-loop/{second}/start"
    git(h.loop, "update-ref", moved, h.head())
    h.wiring.stop({"run_id": second})
    assert git(h.loop, "rev-parse", moved) == h.head() and h.run(second).meta["start_ref_state"] == "kept"


def test_a_saved_start_ref_must_be_this_runs_own(tmp_path):
    h = LH(tmp_path)
    fake_approved(h)
    _prepared, run_id = prepared_and_committed(h)
    doc = state_doc(h)["loops"]
    item = next(r for r in doc["runs"] if r["run_id"] == run_id)
    for bad in ({"start_ref": "refs/heads/main"}, {"start_ref": "refs/heads/mc-loop/other/start"},
                {"start_commit": "x" * 40}, {"start_commit": None}):
        w = loop_wiring.LoopWiring(h.launcher)
        w.load({**doc, "runs": [{**item, **bad}]})
        assert not w.runs, bad
    alone = {k: v for k, v in item.items() if k != "start_commit"}
    w = loop_wiring.LoopWiring(h.launcher)
    w.load({**doc, "runs": [alone]})
    assert not w.runs
    w.load({**doc, "runs": [item]})
    assert run_id in w.runs


# --- labels -----------------------------------------------------------------------------------------------------------------
RULES_WORDS = r"(?:original rules|rules: new|rules: unknown|rules = (?:v\d{1,6}|the approved version)" \
              r"(?: \(approved(?:, -?\d+\.\d{3} unseen)?\))?)"
LABEL_RX = re.compile(RULES_WORDS + r"; grader: (?:unknown|eval baseline (?:initial|[0-9a-f]{7}))")
FILE_SENTINEL = "zqxsecretname"
def test_pin_labels_say_what_each_commit_holds_at_each_privacy_level(tmp_path):
    h = LH(tmp_path)
    first = h.head()
    approved = fake_approved(h)
    spec = json.loads((h.loop / "loop.json").read_text())
    # a later main commit: other rules, and a grader whose eval baseline is a named commit
    named = commit(h.loop, {"harness/skills/div.md": f"rule: div\n{SECRET}\n"},
                   "eval: one pool over every split, for the fixed events grader")
    newest = commit(h.loop, {"loop.json": json.dumps({**spec, "baseline": named})}, "point the baseline")
    for privacy in ("off", "semi", "full"):
        answer = h.wiring.pin({"repo": h.repo_id, "privacy": privacy})
        labels = {c["commit"]: c["label"] for c in answer["commits"]}
        assert labels[first] == "original rules; grader: eval baseline initial"
        assert labels[approved] == "rules = v3 (approved); grader: eval baseline initial"
        assert labels[named] == "rules: new; grader: eval baseline initial"
        shown = f"grader: eval baseline {named[:7]}"
        if privacy == "off":
            assert labels[newest] == f"rules: new; {shown} (eval: one pool over every split,...)"
        else:  # the commit subject is hidden, as the commit subjects are everywhere at semi and full
            assert labels[newest] == f"rules: new; {shown}"
        text = json.dumps(answer)
        assert SECRET not in text and "skills" not in text and "div.md" not in text and "rule:" not in text
        prepared = h.wiring.prepare(h.body(privacy=privacy))
        pin_line = next(x for x in lines_of(prepared) if x.startswith("Grader pin: "))
        assert pin_line.startswith(f"Grader pin: {newest} (grader hash ") and pin_line.endswith(f"; {labels[newest]}")
        if privacy != "off":  # fix round: an allow-list, not a deny-list
            assert all(LABEL_RX.fullmatch(label) for label in labels.values()), labels
    # the labels' git reads are cached per repo: a second listing reads no harness tree or loop.json again
    calls = []
    real = h.wiring.loop_git

    def counting(cwd, args, **kw):
        calls.append((kw.get("stdin") or b"").decode())
        return real(cwd, args, **kw)
    h.wiring.loop_git = counting
    h.wiring.pin({"repo": h.repo_id, "privacy": "semi"})
    assert calls and not [x for x in calls if ":harness" in x or ":loop.json" in x]


@pytest.mark.parametrize("subject", [f"eval: read tasks/{FILE_SENTINEL} first", f"fix {FILE_SENTINEL}.py and more",
                                     f"eval: use harness\\{FILE_SENTINEL} now", f"use {FILE_SENTINEL}.md"])
def test_a_baseline_subject_with_a_file_name_falls_back_to_the_hash(tmp_path, subject):
    h = LH(tmp_path)
    spec = json.loads((h.loop / "loop.json").read_text())
    named = commit(h.loop, {"harness/skills/a.md": "rule: sub\n"}, subject)
    newest = commit(h.loop, {"loop.json": json.dumps({**spec, "baseline": named})}, "point the baseline")
    for privacy in ("off", "semi", "full"):
        answer = h.wiring.pin({"repo": h.repo_id, "privacy": privacy})
        label = next(c["label"] for c in answer["commits"] if c["commit"] == newest)
        assert label == f"rules: new; grader: eval baseline {named[:7]}", label
        assert FILE_SENTINEL not in json.dumps(answer) and LABEL_RX.fullmatch(label)
        assert FILE_SENTINEL not in h.wiring.prepare(h.body(privacy=privacy))["summary"]


def test_harness_text_and_file_names_never_reach_a_label_at_any_privacy(tmp_path):
    h = LH(tmp_path)
    fake_approved(h, files={f"harness/skills/{FILE_SENTINEL}.md": f"{SECRET}\n"})
    commit(h.loop, {f"harness/{FILE_SENTINEL}/x.md": f"{SECRET} again\n"}, "more rules")
    for privacy in ("off", "semi", "full"):
        answer = h.wiring.pin({"repo": h.repo_id, "privacy": privacy})
        text = json.dumps(answer["commits"]) + json.dumps(answer["approved"])
        assert SECRET not in text and FILE_SENTINEL not in text
        assert all(LABEL_RX.fullmatch(c["label"]) for c in answer["commits"])
        summary = h.wiring.prepare(h.body(privacy=privacy))["summary"]
        assert SECRET not in summary and FILE_SENTINEL not in summary


# --- fix round L3: one mapping for the labels and the start number -----------------------------------------------------------
def test_the_label_hash_is_the_exports_hash_so_labels_and_numbers_agree(tmp_path):
    h = LH(tmp_path)
    commits = [h.head()]
    commits.append(commit(h.loop, {"harness/skills/deep/er/rule.md": "rule: sub\n", "harness/.gitattributes": "*.md text\n"}))
    commits.append(commit(h.loop, {"harness/skills/b.md": "rule: mul\n"}))
    git(h.loop, "update-index", "--chmod=+x", "harness/skills/b.md")  # a mode-only change: another git tree oid
    git(h.loop, "commit", "-q", "-m", "mode only")
    commits.append(h.head())
    oids = h.wiring._harness_oids(h.loop, commits)
    assert oids[commits[-1]] != oids[commits[-2]]
    got = h.wiring._harness_hashes(h.loop, commits)
    assert got == {c: export_hash(h, c) for c in commits}
    assert got[commits[-1]] == got[commits[-2]]  # modes never count, in the export as in the label
    # the label and the summary's words name the same version: the mode-only commit is v1's rules once v1 is known
    h.wiring.versions[h.repo_id] = [{"number": 1, "commit": commits[-2], "tree_hash": got[commits[-2]]}]
    answer = h.wiring.pin({"repo": h.repo_id})
    assert next(c["label"] for c in answer["commits"] if c["commit"] == commits[-1]).startswith("original rules;")
    lines = lines_of(h.wiring.prepare(h.body()))
    assert f"Start version: 1 at commit {commits[-1]}" in lines
    assert "Start from: the pinned commit as is (rules: original)" in lines
    # where the export refuses, there is no hash (and no label match)
    commit(h.loop, {"harness/.gitattributes": "*.md export-ignore\n"})
    assert h.wiring._harness_hashes(h.loop, [h.head()])[h.head()] is None
    with pytest.raises(loops.ExportError):
        export_hash(h, h.head())


def test_a_raw_tree_object_is_read_strictly():
    oid = bytes(range(20))
    good = b"100644 a.md\0" + oid + b"40000 sub\0" + oid
    assert loop_wiring.parse_tree_object(good, 20) == [("100644", "a.md", oid.hex()), ("40000", "sub", oid.hex())]
    assert loop_wiring.parse_tree_object(b"", 20) == []
    assert loop_wiring.parse_tree_object(good[:-1], 20) is None  # cut short
    assert loop_wiring.parse_tree_object(b"100644 a/b\0" + oid, 20) is None  # a slash in a name
    assert loop_wiring.parse_tree_object(b"100644 \xff\0" + oid, 20) is None  # not UTF-8
    assert loop_wiring.parse_tree_object(good, 21) is None


# --- fix round M1: the headroom per start choice -------------------------------------------------------------------------------
def measured(h: LH, run_id: str) -> None:
    run = h.run(run_id)
    h.drive(run_id, propose=idle_proposer, until=lambda: run.runner.s["noise"] is not None)
    h.wiring.stop({"run_id": run_id})


@pytest.mark.parametrize("first", ["approved", "pin"])
def test_the_headroom_share_belongs_to_the_start_it_was_measured_for(tmp_path, first):
    h = LH(tmp_path)
    fake_approved(h)
    _prepared, run_id = prepared_and_committed(h, start=first)
    measured(h, run_id)
    answer = h.wiring.pin({"repo": h.repo_id})
    other = "pin" if first == "approved" else "approved"
    assert answer["headrooms"][first]["share"] is not None and answer["headrooms"][first]["state"] is not None
    assert answer["headrooms"][other]["share"] is None and answer["headrooms"][other]["state"] is None
    assert answer["headroom"] == answer["headrooms"]["approved"]  # the default start's
    # a later pin with the same grader: the same start rules still find it; other grader files never do
    spec = json.loads((h.loop / "loop.json").read_text())
    commit(h.loop, {"driver.md": "other words\n"})
    assert h.wiring.pin({"repo": h.repo_id})["headrooms"][first]["share"] is not None
    commit(h.loop, {"loop.json": json.dumps({**spec, "goal": "Answer small arithmetic questions well"})})
    assert h.wiring.pin({"repo": h.repo_id})["headrooms"][first]["share"] is None


def test_without_an_approved_version_there_is_no_approved_headroom(tmp_path):
    h = LH(tmp_path)
    answer = h.wiring.pin({"repo": h.repo_id})
    assert answer["headrooms"]["approved"] is None and answer["headroom"] == answer["headrooms"]["pin"]


# --- a pin shaped like the pipeline loop's 470dfe6 -------------------------------------------------------------------------------
def test_a_pipeline_shaped_pin_prepares_under_both_starts(tmp_path):
    """470dfe6's shape: rung 5B, candidates' code runs (task.PARALLEL-style tasks), a headroom band, harness/skills/,
    and an eval baseline that is a full commit id in its own history whose subject has punctuation."""
    h = LH(tmp_path)
    spec = json.loads((h.loop / "loop.json").read_text())
    baseline = commit(h.loop, {"harness/skills/README.md": "skills go here\n"},
                      "eval: one pool over every (repeat, item) pair, 4 at a time")
    pin = commit(h.loop, {"loop.json": json.dumps({**spec, "rung": "5B", "runs_candidate_code": True,
                                                    "headroom": [0.3, 0.7], "baseline": baseline})},
                 f"loop.json: baseline = {baseline[:7]}, the commit with the pooled eval")
    fake_approved(h, files={"harness/skills/parallel.md": "rule: sub\n"})
    answer = h.wiring.pin({"repo": h.repo_id, "privacy": "off"})
    assert answer["commit"] == pin and answer["start_default"] == "approved"
    label = next(c["label"] for c in answer["commits"] if c["commit"] == pin)
    assert label == f"original rules; grader: eval baseline {baseline[:7]} (eval: one pool over every (repeat,...)"
    for start, words in (("pin", "Start from: the pinned commit as is (rules: original)"),
                         ("approved", f"Start from: approved version 3 (its rules on grader pin {pin[:7]})")):
        prepared = h.wiring.prepare(h.body(start=start, privacy="off"))
        lines = lines_of(prepared)
        assert words in lines and prepared["may_run_commands"] is True
        assert "Class: any-command. It runs code steered by an agent up to 1 times." in lines


def test_the_harness_oid_cache_stays_bounded(tmp_path, monkeypatch):
    h = LH(tmp_path)
    monkeypatch.setattr(loop_wiring, "MAX_OIDS_CACHED", 3)
    commits = [h.head()]
    for i in range(3):
        commits.append(commit(h.loop, {f"harness/r{i}.md": f"rule {i}\n"}))
    got = h.wiring._harness_oids(h.loop, commits)
    assert all(got[c] == git(h.loop, "rev-parse", f"{c}:harness") for c in commits)
    assert len(h.wiring._oids[launcher._norm_path(str(h.loop))]) <= 4


def test_the_approved_versions_unseen_score_is_in_its_label_after_a_real_loop(tmp_path):
    """End to end: a loop approves v2; the next setup defaults to it, its label carries the recorded unseen mean, and the
    next run starts as v2 on a start commit."""
    h = LH(tmp_path)
    pin = h.head()
    run_id = h.start_loop()
    h.drive(run_id)
    h.decide(run_id)
    h.settle(run_id)
    h.go_live()  # 5.2 D3: the approved version goes live in its own Hello step
    v2 = h.run(run_id).runner._version(2)
    unseen = v2["scores"]["holdout"]
    assert unseen is not None and git(h.loop, "rev-parse", loop_wiring.ACTIVE_REF) == v2["commit"]
    answer = h.wiring.pin({"repo": h.repo_id, "privacy": "full"})
    assert answer["approved"] == {"commit": v2["commit"], "version": 2, "unseen": unseen}
    assert answer["start_default"] == "approved"
    labels = {c["commit"]: c["label"] for c in answer["commits"]}
    assert labels[v2["commit"]] == f"rules = v2 (approved, {unseen:.3f} unseen); grader: eval baseline initial"
    assert labels[pin] == "original rules; grader: eval baseline initial"
    prepared, second = prepared_and_committed(h)
    assert f"Start from: approved version 2 (its rules on grader pin {pin[:7]})" in lines_of(prepared)
    start = h.run(second).runner.s["run"]["start"]
    assert start["number"] == 2 and start["commit"] != pin and start["tree_hash"] == v2["tree_hash"]
    assert h.run(second).runner.s["next_number"] == 3


# --- the cat-file reader ----------------------------------------------------------------------------------------------------
def test_the_cat_file_answers_are_read_strictly():
    oid = "a" * 40
    assert loop_wiring.parse_cat_batch(f"{oid} tree 12\nx:harness missing\n".encode(), 2, False) == \
        [(oid, "tree", b""), None]
    assert loop_wiring.parse_cat_batch(f"{oid} blob 3\nabc\n".encode(), 1, True) == [(oid, "blob", b"abc")]
    assert loop_wiring.parse_cat_batch(f"{oid} blob 3\nab\n".encode(), 1, True) is None  # short
    assert loop_wiring.parse_cat_batch(f"{oid} blob 3\nabcX".encode(), 1, True) is None  # no closing newline
    assert loop_wiring.parse_cat_batch(f"{oid} tree 1\n".encode(), 2, False) is None  # an answer too few
    assert loop_wiring.parse_cat_batch(f"{oid} tree 1\nmore\n".encode(), 1, False) is None  # something after
    assert loop_wiring.parse_cat_batch(b"what is this\n", 1, False) is None
    assert loop_wiring.parse_cat_batch(b"", 0, True) == []


def test_git_for_the_start_runs_without_hooks(tmp_path):
    h = LH(tmp_path)
    fake_approved(h)
    calls = []
    real = h.wiring.loop_git

    def recording(cwd, args, **kw):
        calls.append(list(args))
        return real(cwd, args, **kw)
    h.wiring.loop_git = recording
    prepared_and_committed(h)
    writes = [a for a in calls if {"mktree", "commit-tree", "update-ref"} & set(a)]
    assert {next(x for x in a if x in ("mktree", "commit-tree", "update-ref")) for a in writes} == \
        {"mktree", "commit-tree", "update-ref"}
    assert all("core.hooksPath=" in a and "core.fsmonitor=false" in a for a in writes)
    assert not [a for a in calls if {"read-tree", "checkout", "reset", "commit", "add", "symbolic-ref"} & set(a)]
    ref_moves = [a for a in writes if "update-ref" in a]
    assert len(ref_moves) == 1 and ref_moves[0][-1] == loop_wiring.ZERO_OID  # created, never moved
