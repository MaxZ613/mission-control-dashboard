"""Stage 5.1 loop improvements (docs/briefs/s5-loop-improvements.md), item 1: the proposer sees what was already tried
from the same parent (NOTES_DIR/tried.json and the `{loop_tried}` placeholder).

The leak rule is table-driven over every gate the runner has (loop_runner.GATE_NAMES: loop_gates.GATE_ORDER, check_score
and best_of) and every version status (loop_runner.VERSION_SCHEMA): a version stopped before the unseen look may say its
gate's own words; anything decided at or after that look says only "not kept", and the file never holds an unseen score
in any of the runner's number formats, nor the words unseen, holdout, noise, bar, paired or item. The bounds (5
siblings, 120 lines or 8 KB per diff, 32 KB per file) are checked on the pure builder; one loop driven end to end with
fakes (real git temp repos, a played proposer, the fake model) checks the worktree copy, the prompt and the real diffs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import children
from core.agents import launcher, loop_runner as lr, loop_wiring as W, loops
from core.agents import loop_gates
from loop_wiring_harness import PROPOSER_JSON, LH, add_rule, git

pytestmark = pytest.mark.timeout(240)

C1, C2 = "1" * 40, "2" * 40
# the practice and check scores in the table (their digits never overlap the unseen values below)
PARENT_SCORES = {"train": 0.333, "dev": 0.444, "holdout": 0.7771}
SIBLING_SCORES = {"train": 0.111, "dev": 0.222}
UNSEEN = (0.8765, 0.1357, 0.0246, 0.9135, 0.7771, -0.0582)  # holdout scores, improvement, bar, an item, a paired mean
FORBIDDEN_WORDS = ("unseen", "holdout", "noise", "bar", "paired", "item")
STATUSES = sorted(lr.VERSION_SCHEMA["status"][1])


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


def renderings(value: float) -> set[str]:
    """Every way the runner (and its feed, gates and card) prints a number: .3f, signed, bare, .2f, repr."""
    out = {f"{value:.3f}", f"{value:+.3f}", f"{abs(value):.3f}", f"{value:.2f}", repr(value), str(value),
           f"{abs(value):.3f}"[1:]}
    return {s for s in out if len(s.strip("+-0.")) >= 2}


def unseen_strings() -> set[str]:
    return {s for v in UNSEEN for s in renderings(v)}


def version(number, status, *, parent=1, gate=None, reason="", lines=(), scores=None, unseen=False):
    v = lr._new_version(number, f"{number}" * 40 if number < 10 else C2, "a" * 64, parent, number - 1, status)
    v["scores"].update(scores if scores is not None else SIBLING_SCORES)
    if gate is not None:
        v["gate"] = {"gate": gate, "passed": False, "reason": reason, "code": gate}
    v["lines"] = [dict(line) for line in lines]
    if unseen:  # what the runner keeps for a version scored on the unseen items: none of it may reach the file
        v["scores"]["holdout"] = 0.8765
        v["holdout_items"] = {"b" * 64: 0.9135}
        v["holdout_passes"] = {"b" * 64: True}
        v["judgement"] = {"improvement": 0.1357, "bar": 0.0246, "label": "within_noise", "against": 1}
    return v


def start_version():
    v = lr._new_version(1, C1, "f" * 64, None, 0, "start")
    v["scores"].update(PARENT_SCORES)
    v["holdout_items"] = {"b" * 64: 0.7771}
    return v


def state_with(*siblings) -> dict:
    return {str(v["number"]): v for v in (start_version(), *siblings)}


def fake_diff(base, commit):
    return (f"diff --git a/harness/x.md b/harness/x.md\n+rule from {int(commit[-4:])}\n", False)


def ids(doc) -> list[int]:
    """Which sibling each entry is, read from its (fake) diff: entries carry no version numbers."""
    out = []
    for e in doc["tried"]:
        m = re.search(r"from (\d+)|^\+(\d+) ", e["harness_diff"], re.M)
        out.append(int(m.group(1) or m.group(2)))
    return out


def build(versions, parent=1, diff=fake_diff):
    data = W.tried_doc(versions, parent, diff)
    return None if data is None else (data.decode("utf-8"), json.loads(data))


PASSED_CHECK = {"gate": "check_score", "passed": True, "reason": "Better than version 1 on the check days (0.222 against "
                                                                  "0.444)", "code": "passed"}
PASSED_NF = {"gate": "noise_floor", "passed": True, "reason": "Better by 0.136, more than the noise (0.025)",
             "code": "passed"}
# a realistic failing reason per gate (the runner's own wording: loops.py and loop_runner.py)
BEFORE_REASONS = {
    "scope": "Edited files outside harness/",
    "tamper": "Grader files changed",
    "repeat": "Same as version 1: skipped",
    "budget": "Too long: a line is over 400 characters",
    "rung": "Patch too big: 45 changed lines (the limit is 40)",
    "hard_checks": "Failed check: no overlaps",
    "check_score": "Not better than version 1 on the check days",
    "best_of": "Not picked: version 3 did better on the check days",
    "repeat_kind": "Skipped: too like 2 earlier tries that made no clear difference on the check days",  # 5.2 D2
}
UNSEEN_REASONS = {  # every one of these carries what must not leak
    "noise_floor": "Better by 0.136: within noise (0.025)",
    "paired": "Better on average (+0.876 per day), but within the noise",
    "item_check": "Broke 2 items that used to pass",
    "cost_quality": "Costs 40% more per run than its parent (allowed 20%): needs a gain over 0.090, got 0.070",  # D5
    "slice_guard": "Made slice 2 of 3 worse by 0.090 (allowed 0.060)",  # 5.2 D5
}


def test_every_runner_gate_is_classified_before_or_at_the_unseen_look():
    assert W.BEFORE_UNSEEN_GATES | W.UNSEEN_GATES == lr.GATE_NAMES
    assert not W.BEFORE_UNSEEN_GATES & W.UNSEEN_GATES
    assert W.UNSEEN_GATES == set(loop_gates.GATE_ORDER[loop_gates.GATE_ORDER.index("noise_floor"):])
    assert set(BEFORE_REASONS) == W.BEFORE_UNSEEN_GATES and set(UNSEEN_REASONS) == W.UNSEEN_GATES


def leak_cases():
    cases = []
    for gate in sorted(W.BEFORE_UNSEEN_GATES):
        status = "not_picked" if gate == "best_of" else "turned_down"
        words = W.BEST_OF_WORDS if gate == "best_of" else BEFORE_REASONS[gate]  # no other version's number
        cases.append(pytest.param(version(2, status, gate=gate, reason=BEFORE_REASONS[gate]), words,
                                  id=f"{gate}-before"))
    # the same pre-gates failing at the unseen look itself (the check-score winner's unseen eval: a hard check failed
    # on the unseen items, or its harness or grader export was refused there): decided at the look, so "not kept"
    for gate in ("hard_checks", "scope", "tamper"):
        cases.append(pytest.param(version(2, "turned_down", gate=gate, reason=f"{BEFORE_REASONS[gate]} on the unseen days",
                                          lines=[PASSED_CHECK], unseen=gate == "hard_checks"),
                                  W.NOT_KEPT, id=f"{gate}-at-unseen"))
    for gate in sorted(W.UNSEEN_GATES):
        lines = [PASSED_CHECK] + ([PASSED_NF] if gate != "noise_floor" else [])
        cases.append(pytest.param(version(2, "turned_down", gate=gate, reason=UNSEEN_REASONS[gate], lines=lines,
                                          unseen=True), W.NOT_KEPT, id=f"{gate}-unseen"))
    for status in ("rejected", "superseded", "dropped"):  # the user's turn-down; a superseded or dropped card
        cases.append(pytest.param(version(2, status, lines=[PASSED_CHECK, PASSED_NF], unseen=True), W.NOT_KEPT,
                                  id=f"{status}-card"))
    cases.append(pytest.param(version(2, "dropped"), W.NOT_KEPT, id="dropped-early"))
    # belt and braces: each clause of the rule holds on its own (a record whose gate lines were cut to their last 20,
    # or a decided card that still carries an older gate record)
    cases.append(pytest.param(version(2, "turned_down", gate="paired", reason=UNSEEN_REASONS["paired"], unseen=True),
                              W.NOT_KEPT, id="unseen-gate-without-lines"))
    for status in ("rejected", "superseded", "dropped"):
        cases.append(pytest.param(version(2, status, gate="budget", reason=BEFORE_REASONS["budget"], unseen=True),
                                  W.NOT_KEPT, id=f"{status}-with-an-old-gate"))
    # fix round L2, the second guard: whatever the (trimmed) lines say, what the unseen look leaves behind counts
    cases.append(pytest.param(version(2, "turned_down", gate="hard_checks", reason="Failed check: no overlaps",
                                      unseen=True), W.NOT_KEPT, id="hard-check-with-unseen-scores-no-lines"))
    only_score = version(2, "turned_down", gate="hard_checks", reason="Failed check: no overlaps")
    only_score["scores"]["holdout"] = 0.8765
    cases.append(pytest.param(only_score, W.NOT_KEPT, id="hard-check-with-an-unseen-score-only"))
    for field, value in (("holdout_items", {"b" * 64: 0.9135}), ("holdout_passes", {"b" * 64: False}),
                         ("judgement", {"improvement": 0.1357, "bar": 0.0246, "label": "within_noise", "against": 1})):
        only = version(2, "turned_down", gate="hard_checks", reason="Failed check: no overlaps")
        only[field] = value
        cases.append(pytest.param(only, W.NOT_KEPT, id=f"hard-check-with-{field}-only"))
    cases.append(pytest.param(version(2, "crashed", scores={"train": 0.111, "dev": None}), W.CRASHED_WORDS,
                              id="crashed-before"))
    cases.append(pytest.param(version(2, "crashed", lines=[PASSED_CHECK]), W.NOT_KEPT, id="crashed-at-unseen"))
    return cases


@pytest.mark.parametrize("sibling, outcome", leak_cases())
def test_the_leak_rule_each_outcome_says_exactly_the_allowed_words(sibling, outcome):
    text, doc = build(state_with(sibling))
    assert doc["parent"] == 1 and len(doc["tried"]) == 1
    entry = doc["tried"][0]
    assert entry == {"try": 1, "harness_diff": fake_diff(C1, sibling["commit"])[0], "outcome": outcome,
                     "kind": None, "target_slices": None,  # 5.2 D2 (a record with no SIM fields filled in)
                     "practice": {"version": SIBLING_SCORES["train"], "parent": 0.333},
                     "check": {"version": sibling["scores"]["dev"], "parent": 0.444}}
    found = [s for s in unseen_strings() if s in text]
    assert found == [], f"unseen numbers in the file: {found}"
    if outcome == W.NOT_KEPT:
        lowered = text.lower()
        assert [w for w in FORBIDDEN_WORDS if w in lowered] == []
        assert sibling["gate"] is None or sibling["gate"]["reason"] not in text


def test_every_version_status_is_either_listed_or_not_a_sibling():
    covered = {p.values[0]["status"] for p in leak_cases()}
    assert covered | W.NOT_SIBLINGS == set(STATUSES)
    for status in sorted(W.NOT_SIBLINGS - {"start"}):  # pending, approved, still being tried: not siblings
        assert build(state_with(version(2, status, lines=[PASSED_CHECK], unseen=True))) is None, status


def test_only_same_parent_siblings_newest_first_and_at_most_five():
    siblings = [version(n, "turned_down", gate="check_score", reason=BEFORE_REASONS["check_score"])
                for n in range(2, 10)]
    for v in siblings:
        v["commit"] = f"{v['number']:040d}"
    other = version(10, "turned_down", parent=3, gate="scope", reason="Edited files outside harness/")
    other["commit"] = f"{10:040d}"
    _text, doc = build(state_with(*siblings, other))
    assert ids(doc) == [9, 8, 7, 6, 5] and [e["try"] for e in doc["tried"]] == [1, 2, 3, 4, 5]
    assert W.MAX_TRIED == 5
    # version 3's own siblings: only the one built from it
    versions = state_with(*siblings, other)
    _text, doc3 = build(versions, parent=3)
    assert doc3["parent"] == 3 and ids(doc3) == [10]
    assert doc3["tried"][0]["practice"]["parent"] == SIBLING_SCORES["train"]  # version 3's own scores beside it


def test_no_sibling_or_an_unknown_parent_means_no_file():
    assert W.tried_doc(state_with(), 1, fake_diff) is None
    assert W.tried_doc(state_with(version(2, "turned_down", gate="scope", reason="x")), 7, fake_diff) is None


class FakeGit:
    def __init__(self, out: bytes, code=0, complete=True):
        self.out, self.code, self.complete, self.calls = out, code, complete, []

    def __call__(self, cwd, args, **kw):
        self.calls.append((cwd, list(args), kw))
        return loops.LoopGitResult(self.code, self.out, self.complete)


def test_each_diff_is_cut_at_120_lines_or_8_kb_with_a_cut_line(tmp_path):
    lines = b"".join(b"+line %03d\n" % i for i in range(200))
    fake = FakeGit(lines)
    text, cut = W.harness_diff(fake, tmp_path, C1, C2, W.MAX_TRIED_DIFF_LINES, W.MAX_TRIED_DIFF_BYTES)
    assert cut and text.count("\n") == 120 and text.endswith("+line 119\n")
    cwd, args, kw = fake.calls[0]
    # git diff <parent> <version> -- harness/, with NO_HOOKS, no external diff or textconv, its output bounded
    assert args[:4] == list(W.NO_HOOKS) and args[4] == "diff" and args[-4:] == [C1, C2, "--", "harness/"]
    assert {"--no-ext-diff", "--no-textconv", "--no-color"} <= set(args) and kw["max_out"] == 8 * 1024 + 1
    wide = FakeGit(b"".join(b"+" + b"x" * 199 + b"\n" for _ in range(60)))  # 60 lines of 200 bytes: 12 KB
    text, cut = W.harness_diff(wide, tmp_path, C1, C2, W.MAX_TRIED_DIFF_LINES, W.MAX_TRIED_DIFF_BYTES)
    assert cut and len(text.encode()) <= 8 * 1024 and text.count("\n") == 40
    short_text, short_cut = W.harness_diff(FakeGit(b"+a\n-b\n"), tmp_path, C1, C2, 120, 8192)
    assert (short_text, short_cut) == ("+a\n-b\n", False)
    assert W.harness_diff(FakeGit(b"+a\n", complete=False), tmp_path, C1, C2, 120, 8192) == ("+a\n", True)
    assert W.harness_diff(FakeGit(b"", code=128), tmp_path, C1, C2, 120, 8192) is None
    # fix round L3: a result that doesn't say whether it was complete counts as cut
    class Bare:
        code, out = 0, b"+a\n"
    assert W.harness_diff(lambda cwd, args, **kw: Bare(), tmp_path, C1, C2, 120, 8192) == ("+a\n", True)
    assert W.harness_diff(FakeGit(b"+a\n"), tmp_path, "HEAD", C2, 120, 8192) is None  # commits only
    # in the file, a cut diff ends with the "(cut)" line
    _t, doc = build(state_with(version(2, "turned_down", gate="scope", reason="x")),
                    diff=lambda a, b: W.harness_diff(fake, tmp_path, a, b, 120, 8192))
    assert doc["tried"][0]["harness_diff"].endswith("+line 119\n(cut)\n")


def test_the_whole_file_is_at_most_32_kb_dropping_the_oldest_first():
    siblings = []
    for n in range(2, 7):
        v = version(n, "turned_down", gate="scope", reason="Edited files outside harness/")
        v["commit"] = f"{n:040d}"
        siblings.append(v)
    big = lambda a, b: ("".join(f"+{b[-1]} " + "y" * 90 + "\n" for _ in range(80)), False)  # ~7.4 KB each  # noqa: E731
    data = W.tried_doc(state_with(*siblings), 1, big)
    doc = json.loads(data)
    assert len(data) <= W.MAX_TRIED_BYTES == 32 * 1024
    kept = ids(doc)
    assert kept == [6, 5, 4, 3] and kept == sorted(kept, reverse=True)  # version 2, the oldest, went
    small = W.tried_doc(state_with(*siblings), 1, fake_diff)
    assert ids(json.loads(small)) == [6, 5, 4, 3, 2]


def test_a_numbering_gap_between_siblings_changes_nothing_in_the_file():
    """Fix round M1: v2 then v5 (versions 3 and 4 built on a pending card in between) reads exactly as v2 then v3."""
    def pair(newer: int):
        older = version(2, "turned_down", gate="check_score", reason=BEFORE_REASONS["check_score"])
        new = version(newer, "not_picked", gate="best_of", reason=f"Not picked: version {newer + 1} did better on the "
                                                                   "check days")
        new["commit"] = "c" * 40  # the same commits either way: only the numbers differ
        older["commit"] = "b" * 40
        return state_with(older, new)
    same = lambda base, commit: (f"+rule {commit[:2]}\n", False)  # noqa: E731
    gap, no_gap = W.tried_doc(pair(5), 1, same), W.tried_doc(pair(3), 1, same)
    assert gap == no_gap
    doc = json.loads(gap)
    assert [e["try"] for e in doc["tried"]] == [1, 2] and doc["tried"][0]["outcome"] == W.BEST_OF_WORDS
    assert not re.search(r"version [0-9]", gap.decode().replace("version 1 on", ""))  # only the parent is named


def test_a_diff_git_could_not_give_is_null_not_a_guess():
    _t, doc = build(state_with(version(2, "turned_down", gate="scope", reason="x")), diff=lambda a, b: None)
    assert doc["tried"][0]["harness_diff"] is None


# --- the template -------------------------------------------------------------------------------------------------------
def test_the_proposer_template_names_the_file_and_its_placeholders_are_the_loop_set():
    template = launcher.parse_template(PROPOSER_JSON, "loop-proposer")
    loop_names = {n for n, kind in launcher.PLACEHOLDERS.items() if kind == "loop"}
    assert "loop_tried" in loop_names and set(template.placeholders) == loop_names
    prompt = json.loads(PROPOSER_JSON)["prompt"]
    assert "{loop_tried}" in prompt and "try something different" in prompt
    other = {"id": "smoke", "title": "Smoke", "prompt": "see {loop_tried}", "permission_mode": "plan",
             "models": ["sonnet"], "allowed_tools": ["Read"], "disallowed_tools": [], "max_turns": 3}
    with pytest.raises(launcher.TemplateError):
        launcher.parse_template(json.dumps(other).encode(), "smoke")


# --- end to end (fakes: real git temp repos, a played proposer, the fake model) ----------------------------------------------
def outside_only(h: LH, spawned: dict) -> None:
    (Path(spawned["cwd"]) / "outside.txt").write_text("not the harness\n", encoding="utf-8")
    from loop_wiring_harness import result
    h.jobs.finish(spawned["pid"], result(session_id=None, total_cost_usd=0.05))


def test_a_proposer_gets_its_parents_tried_list_and_a_new_parent_starts_empty(tmp_path):
    h = LH(tmp_path)
    seen: list[dict] = []
    copies: list[bool] = []  # the run's own copy of the tried list, while the run is still going
    plays = [outside_only, add_rule("sub", extra={"loop.json": "{}"}), add_rule("sub", "mul"), add_rule("mul")]

    def propose(h_, spawned):
        wt = Path(spawned["cwd"])
        tried = wt / W.NOTES_DIR / W.TRIED_FILE
        seen.append({"prompt": spawned["stdin"].data.decode(), "tried": tried.read_text("utf-8") if tried.exists()
                     else None})
        copies.extend(p.is_file() and not p.is_symlink()
                      for p in (h_.store_dir / launcher.LAUNCH_DIR / W.LOOPS_DIR).glob("*/notes/tried-v1.json"))
        plays[len(seen) - 1](h_, spawned)

    run_id = h.start_loop(iterations=4, plateau=3)
    h.drive(run_id, propose=propose)
    run = h.run(run_id)
    card = run.runner.pending_card()
    assert card is not None and card["version"] == 4 and len(seen) >= 3  # try 4 may already build on the card
    h.decide(run_id, approve_it=True)
    h.drive(run_id, propose=propose, until=lambda: run.stopped())
    versions = run.runner.s["versions"]
    assert [versions[str(n)]["status"] for n in (2, 3, 4)] == ["turned_down", "turned_down", "approved"]

    # try 1: nothing tried yet from version 1
    assert seen[0]["tried"] is None and "not kept: none (none means" in seen[0]["prompt"]
    # try 2: version 2 (only outside harness/: an empty diff), in the gate's own words
    doc2 = json.loads(seen[1]["tried"])
    assert f"not kept: {W.NOTES_DIR}/{W.TRIED_FILE} (none" in seen[1]["prompt"]
    assert doc2["parent"] == 1 and [e["try"] for e in doc2["tried"]] == [1]
    assert doc2["tried"][0]["harness_diff"] == "" and doc2["tried"][0]["outcome"] == "Edited files outside harness/"
    # try 3: versions 3 and 2, newest first; version 3's diff is git's own
    doc3 = json.loads(seen[2]["tried"])
    assert [e["try"] for e in doc3["tried"]] == [1, 2] and doc3["tried"][1] == doc2["tried"][0] | {"try": 2}
    pin = run.meta["pin"]
    expect = git(h.loop, "diff", pin, versions["3"]["commit"], "--", "harness/")
    assert doc3["tried"][0]["harness_diff"].strip() == expect.strip() and "+rule: sub" in expect
    assert doc3["tried"][0]["practice"]["parent"] == round(versions["1"]["scores"]["train"], 3)
    # try 4 builds on version 4 (approved): its list starts empty
    assert len(seen) == 4 and seen[3]["tried"] is None and "version 4" in seen[3]["prompt"]
    assert "not kept: none (none means" in seen[3]["prompt"]
    # the file never lands in a candidate's commit
    for n in (2, 3, 4):
        names = git(h.loop, "show", "--name-only", "--format=", versions[str(n)]["commit"]).split()
        assert not any(name.startswith(W.NOTES_DIR) for name in names)
    # the run's own copy was a regular file under its notes folder while the run went on (C9 fix round S-1: the
    # notes folder goes when the run ends)
    notes = h.store_dir / launcher.LAUNCH_DIR / W.LOOPS_DIR / run_id / "notes"
    assert copies and all(copies) and not notes.exists()


# --- fix round L4: the file is written only as a new regular file ------------------------------------------------------------
def junction(link: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    done = children.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    if done.returncode != 0:
        pytest.skip("no junctions here")


def test_write_regular_replaces_a_regular_file_and_refuses_anything_else(tmp_path):
    path = tmp_path / "f.json"
    path.write_bytes(b"old")
    assert W.write_regular(path, b"new") and path.read_bytes() == b"new"
    folder = tmp_path / "d.json"
    folder.mkdir()
    assert not W.write_regular(folder, b"x") and folder.is_dir()
    outside = tmp_path / "outside"
    junction(tmp_path / "j.json", outside)
    assert not W.write_regular(tmp_path / "j.json", b"x") and list(outside.iterdir()) == []
    try:
        (tmp_path / "s.json").symlink_to(tmp_path / "target.json")
    except OSError:
        return  # no symlink privilege: the junction case above stands for links
    assert not W.write_regular(tmp_path / "s.json", b"x") and not (tmp_path / "target.json").exists()


def test_the_tried_file_is_never_written_through_a_link_or_onto_a_non_file(tmp_path, monkeypatch):
    h = LH(tmp_path)
    run = h.run(h.start_loop())
    data = b'{"parent": 1, "tried": []}'
    monkeypatch.setattr(W, "tried_doc", lambda *a, **kw: data)
    good = tmp_path / "wt-good"
    good.mkdir()
    assert h.wiring._write_tried(run, good, {"number": 1}) == f"{W.NOTES_DIR}/{W.TRIED_FILE}"
    assert (good / W.NOTES_DIR / W.TRIED_FILE).read_bytes() == data
    assert h.wiring._write_tried(run, good, {"number": 1}) != "none"  # an earlier regular copy is replaced
    linked = tmp_path / "wt-linked"
    linked.mkdir()
    outside = tmp_path / "outside"
    junction(linked / W.NOTES_DIR, outside)
    assert h.wiring._write_tried(run, linked, {"number": 1}) == "none" and list(outside.iterdir()) == []
    odd = tmp_path / "wt-odd"
    (odd / W.NOTES_DIR / W.TRIED_FILE).mkdir(parents=True)
    assert h.wiring._write_tried(run, odd, {"number": 1}) == "none"
    assert (odd / W.NOTES_DIR / W.TRIED_FILE).is_dir()
