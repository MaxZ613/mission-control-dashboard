"""Stage 5.1 C4: the pure parts of a loop (core/agents/loops.py): loop.json, the tree hash, the eval file, every gate of
plan §7 and the proposer's rules as data. The git-backed parts (export, diffs, template, new_loop) are in
test_loops_c4_git.py."""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from core.agents import launcher, loops
from core.agents import loop_gates
from core.agents.loops import LoopError

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_SPEC = ROOT / "loop-template" / "loop.json"
C = "a" * 40
H = "b" * 64


def spec_doc(**over) -> dict:
    doc = {"name": "cal", "goal": "Plan my week like I would", "item_noun": "day", "primary": "accuracy",
           "direction": "max", "baseline": C, "splits": {"train": 30, "dev": 12, "holdout": 12}, "rung": "5B",
           "budgets": {}, "models": {"proposer": "sonnet", "eval": "haiku"}, "runs_candidate_code": False}
    doc.update(over)
    return {k: v for k, v in doc.items() if v is not DROP}


DROP = object()


def parse(doc) -> loops.LoopSpec:
    return loops.parse_loop_spec(json.dumps(doc).encode())


# --- loop.json ------------------------------------------------------------------------------------------------------------
def test_the_template_loop_json_parses_with_its_budgets():
    spec = loops.parse_loop_spec(TEMPLATE_SPEC.read_bytes())
    assert (spec.name, spec.rung, spec.direction, spec.baseline, spec.best_of) == ("toy-arithmetic", "5A", "max",
                                                                                   "initial", 1)
    assert spec.budgets["max_patch_lines"] == 40 and spec.budgets["fixed_margin"] == 0.02
    assert spec.sha256 == hashlib.sha256(TEMPLATE_SPEC.read_bytes()).hexdigest()


def test_defaults_fill_missing_budgets_and_best_of():
    spec = parse(spec_doc())
    assert dict(spec.budgets) == {"iterations": 10, "plateau": 4, "cost_cap_usd": 8.0, "max_file_lines": 400,
                                  "max_total_lines": 1500, "max_patch_lines": 40, "fixed_margin": 0.02,
                                  "max_files": 200}
    assert spec.best_of == 1 and spec.item_noun_plural == "days"
    assert (spec.proposer_model, spec.eval_model) == ("sonnet", "haiku")
    assert isinstance(spec.budgets["cost_cap_usd"], float) and type(spec.budgets["iterations"]) is int


@pytest.mark.parametrize("over, words", [
    ({"extra": 1}, "key the loop format does not know"),
    ({"goal": DROP}, "lacks a required key"),
    ({"runs_candidate_code": DROP}, "lacks a required key"),
    ({"name": "Cal"}, "name"), ({"name": "-cal"}, "name"), ({"name": "c" * 41}, "name"), ({"name": 3}, "name"),
    ({"goal": ""}, "goal"), ({"goal": "x" * 121}, "goal"), ({"goal": "two\nlines"}, "goal"), ({"goal": " lead"}, "goal"),
    ({"goal": "a <b>"}, "goal"), ({"goal": "a {x}"}, "goal"), ({"goal": "tab\there"}, "goal"), ({"goal": "x\u2028y"}, "goal"),
    ({"goal": 5}, "goal"), ({"goal": "a‮b"}, "goal"), ({"goal": "a​b"}, "goal"), ({"goal": "a⁦b"}, "goal"),
    ({"goal": "﻿a"}, "goal"),
    ({"item_noun": "Day"}, "item noun"), ({"item_noun": "d"}, "item noun"), ({"item_noun": "d" * 17}, "item noun"),
    ({"item_noun": "two words"}, "item noun"), ({"item_noun_plural": "Days"}, "plural"),
    ({"primary": "Accuracy"}, "primary"), ({"primary": "9a"}, "primary"),
    ({"direction": "up"}, "direction"),
    ({"baseline": "HEAD"}, "baseline"), ({"baseline": "a" * 39}, "baseline"), ({"baseline": "A" * 40}, "baseline"),
    ({"splits": {"train": 1, "dev": 2}}, "split"), ({"splits": {"train": 0, "dev": 2, "holdout": 2}}, "split"),
    ({"splits": {"train": 1, "dev": 1, "holdout": 2}}, "split"), ({"splits": {"train": 1, "dev": 2, "holdout": 1}}, "split"),
    ({"splits": {"train": 1, "dev": 2, "holdout": 5001}}, "split"), ({"splits": {"train": 1.0, "dev": 2, "holdout": 2}}, "split"),
    ({"splits": {"train": True, "dev": 2, "holdout": 2}}, "split"),
    ({"rung": "5C"}, "rung"), ({"rung": "5a"}, "rung"),
    ({"budgets": {"speed": 1}}, "budgets"), ({"budgets": []}, "budgets"),
    ({"budgets": {"iterations": 0}}, "iterations"), ({"budgets": {"iterations": 51}}, "iterations"),
    ({"budgets": {"iterations": 10.0}}, "iterations"), ({"budgets": {"plateau": True}}, "plateau"),
    ({"budgets": {"cost_cap_usd": 0.4}}, "cost_cap_usd"), ({"budgets": {"cost_cap_usd": 201}}, "cost_cap_usd"),
    ({"budgets": {"fixed_margin": 0}}, "fixed_margin"), ({"budgets": {"fixed_margin": 0.6}}, "fixed_margin"),
    ({"budgets": {"max_patch_lines": 0}}, "max_patch_lines"), ({"budgets": {"max_file_lines": 2001}}, "max_file_lines"),
    ({"budgets": {"max_total_lines": 49}}, "max_total_lines"),
    ({"budgets": {"max_file_lines": 900, "max_total_lines": 800}}, "smaller than its per-file"),
    ({"models": {"proposer": "sonnet"}}, "models"), ({"models": {"proposer": "gpt-5", "eval": "haiku"}}, "models"),
    ({"models": {"proposer": "sonnet", "eval": "claude-sonnet-9-9"}}, "models"),
    ({"models": {"proposer": "sonnet", "eval": "haiku", "x": "opus"}}, "models"),
    ({"best_of": 0}, "best_of"), ({"best_of": 4}, "best_of"), ({"best_of": True}, "best_of"), ({"best_of": 2.0}, "best_of"),
    ({"runs_candidate_code": "yes"}, "runs_candidate_code"), ({"runs_candidate_code": 0}, "runs_candidate_code"),
])
def test_loop_json_refusals(over, words):
    with pytest.raises(LoopError, match=re.escape(words)):
        parse(spec_doc(**over))


@pytest.mark.parametrize("raw, words", [
    (b"[1]", "not an object"), (b"{", "not valid JSON"), (b"\xff\xfe", "not valid JSON"),
    (b'{"name": "a", "name": "b"}', "not valid JSON"),  # a duplicate key
    (json.dumps(spec_doc()).replace('"budgets": {}', '"budgets": {"fixed_margin": NaN}').encode(), "not valid JSON"),
    (b" " * (loops.MAX_SPEC_BYTES + 1), "too large"), ("{}", "too large"),  # str, not bytes
])
def test_loop_json_raw_refusals(raw, words):
    with pytest.raises(LoopError, match=words):
        loops.parse_loop_spec(raw)


def test_loop_json_bounds_are_inclusive():
    spec = parse(spec_doc(goal="g" * 120, best_of=3, baseline="initial", item_noun="ab",
                          splits={"train": 1, "dev": 2, "holdout": 2},
                          budgets={"iterations": 50, "plateau": 1, "cost_cap_usd": 0.5, "fixed_margin": 0.5,
                                   "max_patch_lines": 1000, "max_file_lines": 20, "max_total_lines": 50}))
    assert spec.best_of == 3 and spec.budgets["fixed_margin"] == 0.5 and spec.goal == "g" * 120
    assert parse(spec_doc(baseline="c" * 64, runs_candidate_code=True)).runs_candidate_code is True


@pytest.mark.parametrize("noun, plural", [("day", "days"), ("task", "tasks"), ("box", "boxes"), ("match", "matches"),
                                          ("query", "queries"), ("key", "keys"), ("bus", "buses"), ("dish", "dishes")])
def test_plural_of(noun, plural):
    assert loops.plural_of(noun) == plural


def test_item_noun_plural_override_and_split_labels_use_plain_words():
    spec = parse(spec_doc(item_noun="person", item_noun_plural="people"))
    assert [loops.split_label(spec, s) for s in loops.SPLITS] == ["practice people", "check people", "unseen people"]
    assert loops.split_label(parse(spec_doc()), "holdout") == "unseen days"


# --- paths and the tree hash ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path, ok", [
    ("immutable/eval.py", True), ("loop.json", True), ("a b/c-d_e.f+g", True), ("harness/skills/x.md", True),
    ("", False), ("/abs", False), ("a/../b", False), ("../x", False), ("./x", False), ("a//b", False), ("a/", False),
    ("a\\b", False), ("c:/x", False), ("a:b", False), ("con", False), ("CON.txt", False), ("dir/nul.json", False),
    ("lpt1", False), ("com9.md", False), ("trailing.", False), ("space ", False), (".hidden", True), ("tab\tx", False),
    ("immutable/.gitattributes", True), (".git/config", False), ("a/.GIT", False), ("..", False), ("a/..", False),
    ("-x", False),
    ("x" * 101, False), ("/".join(["a"] * 21), False), ("é", False), (5, False), ("concert.md", True),
])
def test_safe_rel_path(path, ok):
    assert loops.safe_rel_path(path) is ok


def test_tree_hash_is_the_c0_format():
    entries = [("b.txt", b"two"), ("a/x.md", b"one")]
    want = hashlib.sha256()
    for path, data in sorted(entries):
        want.update(path.encode() + b"\0" + hashlib.sha256(data).hexdigest().encode() + b"\0")
    assert loops.tree_hash_entries(entries) == want.hexdigest()
    assert loops.tree_hash_entries([]) == hashlib.sha256().hexdigest()


def test_tree_hash_refuses_duplicates_and_unsafe_paths():
    with pytest.raises(LoopError, match="twice"):
        loops.tree_hash_entries([("a", b"1"), ("a", b"1")])
    with pytest.raises(LoopError, match="clean relative"):
        loops.tree_hash_entries([("../a", b"1")])


# RG tier run: a part like "aux" or "con" is a Windows device name, refused by safe_rel_path on purpose; keep them out
clean_path_st = st.from_regex(r"[a-z]{1,3}(/[a-z]{1,3}){0,2}", fullmatch=True).filter(
    lambda p: not any(part in loops.WINDOWS_RESERVED for part in p.split("/")))
paths_st = st.lists(clean_path_st, min_size=1, max_size=6, unique=True)


@settings(max_examples=60, deadline=None)
@given(paths=paths_st, data=st.data())
def test_tree_hash_ignores_order_and_sees_every_change(paths, data):
    contents = [data.draw(st.binary(max_size=8)) for _ in paths]
    entries = list(zip(paths, contents))
    base = loops.tree_hash_entries(entries)
    assert loops.tree_hash_entries(list(reversed(entries))) == base  # stable: order does not matter
    i = data.draw(st.integers(0, len(entries) - 1))
    changed = list(entries)
    changed[i] = (entries[i][0], entries[i][1] + b"x")
    assert loops.tree_hash_entries(changed) != base  # a content change
    renamed = list(entries)
    renamed[i] = (entries[i][0] + "z", entries[i][1])
    if renamed[i][0] not in paths:
        assert loops.tree_hash_entries(renamed) != base  # a rename
    if len(entries) > 1:
        assert loops.tree_hash_entries(entries[:i] + entries[i + 1:]) != base  # a removed file


def test_tree_hash_separates_path_from_content():
    assert loops.tree_hash_entries([("ab", b"c")]) != loops.tree_hash_entries([("a", b"bc")])
    assert loops.tree_hash_entries([("a", b""), ("b", b"")]) != loops.tree_hash_entries([("a", b"")])


def test_tree_hash_dir_matches_the_entries_and_include_limits_it(tmp_path):
    (tmp_path / "immutable" / "holdout").mkdir(parents=True)
    (tmp_path / "immutable" / "eval.py").write_bytes(b"print(1)\n")
    (tmp_path / "immutable" / "holdout" / "q.json").write_bytes(b"{}")
    (tmp_path / "loop.json").write_bytes(b"{}")
    (tmp_path / "harness").mkdir()
    (tmp_path / "harness" / "README.md").write_bytes(b"x")
    want = loops.tree_hash_entries([("immutable/eval.py", b"print(1)\n"), ("immutable/holdout/q.json", b"{}"),
                                    ("loop.json", b"{}")])
    assert loops.tree_hash_dir(tmp_path, ["immutable", "loop.json"]) == want
    assert loops.tree_hash_dir(tmp_path, ["immutable", "loop.json", "absent"]) == want
    assert loops.harness_tree_hash(tmp_path / "harness") == loops.tree_hash_entries([("README.md", b"x")])
    (tmp_path / "harness" / "empty").mkdir()  # an empty folder is not hashed (git does not track one either)
    assert loops.harness_tree_hash(tmp_path / "harness") == loops.tree_hash_entries([("README.md", b"x")])


def test_tree_hash_dir_refuses_a_junction_and_a_missing_folder(tmp_path):
    _winapi = pytest.importorskip("_winapi")
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "secret.json").write_bytes(b"{}")
    (tmp_path / "harness").mkdir()
    _winapi.CreateJunction(str(tmp_path / "target"), str(tmp_path / "harness" / "link"))
    with pytest.raises(LoopError, match="link"):
        loops.harness_tree_hash(tmp_path / "harness")
    with pytest.raises(LoopError, match="link"):
        loops.read_tree(tmp_path / "harness", ["link"])
    with pytest.raises(LoopError, match="missing"):
        loops.harness_tree_hash(tmp_path / "nope")
    with pytest.raises(LoopError, match="missing"):
        loops.harness_tree_hash(tmp_path / "harness" / "link")  # the root itself a junction


def test_read_tree_refuses_an_unsafe_name_and_a_huge_tree(tmp_path):
    (tmp_path / "con.md.x").mkdir()
    (tmp_path / "con.md.x" / "f").write_bytes(b"1")
    with pytest.raises(LoopError, match="unsafe"):
        loops.read_tree(tmp_path)
    other = tmp_path.parent / (tmp_path.name + "-b")
    other.mkdir()
    for i in range(4):
        (other / f"f{i}").write_bytes(b"12")
    with pytest.raises(LoopError, match="too large"):
        loops.read_tree(other, max_files=3)
    with pytest.raises(LoopError, match="too large"):
        loops.read_tree(other, max_bytes=7)
    assert len(loops.read_tree(other, max_files=4, max_bytes=8)) == 4


def test_harness_version_record_round_trips_and_refuses():
    version = loops.HarnessVersion(C, H)
    assert loops.HarnessVersion.from_record(version.record()) == version
    for bad in ({"commit": C}, {"commit": C, "tree_hash": H, "x": 1}, {"commit": "HEAD", "tree_hash": H},
                {"commit": C, "tree_hash": "B" * 64}, [C, H]):
        with pytest.raises(LoopError):
            loops.HarnessVersion.from_record(bad)


def test_blob_id_is_gits_object_id():
    assert loops.blob_id(b"a\nb\n") == "422c2b7ab3b3c668038d" "a977e4e93a5fc623169c"  # `git hash-object` of the same bytes
    assert loops.blob_id(b"", 64) == hashlib.sha256(b"blob 0\0").hexdigest()


# --- the eval file --------------------------------------------------------------------------------------------------------
I1, I2 = "1" * 64, "2" * 64


def run_doc(**over) -> dict:
    doc = {"metrics": {"accuracy": 0.5}, "items": {I1: {"score": 1.0, "pass": True}, I2: {"score": 0, "pass": False}},
           "checks": {"no_double_booking": True}, "slices": {"study": 0.25}}
    doc.update(over)
    return doc


def eval_doc(runs=None, **over) -> dict:
    doc = {"format": 1, "split": "dev", "runs": runs or [run_doc()], "cost_usd": 0.01, "model_calls": 2}
    doc.update(over)
    return {k: v for k, v in doc.items() if v is not DROP}


def read(doc, **kw):
    kw.setdefault("split", "dev")
    kw.setdefault("primary", "accuracy")
    return loops.read_eval_file(json.dumps(doc).encode(), **kw)


def test_eval_file_reads_numbers_and_names():
    ev = read(eval_doc(runs=[run_doc(), run_doc(metrics={"accuracy": 0.7})]), runs=2, items=2)
    assert ev.split == "dev" and ev.cost_usd == 0.01 and ev.model_calls == 2 and ev.artifact is None
    assert ev.values("accuracy") == [0.5, 0.7]
    assert ev.runs[0].items[I2] == loops.ItemResult(0.0, False)
    assert ev.runs[0].checks == {"no_double_booking": True} and ev.runs[0].slices == {"study": 0.25}
    train = read(eval_doc(split="train", artifact="out.failures.json"), split="train")
    assert train.artifact == "out.failures.json"


@pytest.mark.parametrize("doc, kw, words", [
    (eval_doc(format=2), {}, "format"), (eval_doc(format=True), {}, "format"), (eval_doc(format=1.0), {}, "format"),
    (eval_doc(split="holdout"), {}, "another split"),
    (eval_doc(extra=1), {}, "known keys"), (eval_doc(model_calls=DROP), {}, "known keys"),
    (eval_doc(cost_usd=-0.01), {}, "cost"), (eval_doc(cost_usd=1000.5), {}, "cost"), (eval_doc(cost_usd="1"), {}, "cost"),
    (eval_doc(model_calls=1.5), {}, "model call"), (eval_doc(model_calls=-1), {}, "model call"),
    (eval_doc(artifact="f.json"), {}, "check or unseen"),
    (eval_doc(split="holdout", artifact="f.json"), {"split": "holdout"}, "check or unseen"),
    (eval_doc(split="train", artifact="../f.json"), {"split": "train"}, "artifact"),
    (eval_doc(split="train", artifact="C:/f.json"), {"split": "train"}, "artifact"),
    (eval_doc(split="train", artifact=5), {"split": "train"}, "artifact"),
    (eval_doc(runs=[run_doc(), run_doc()]), {}, "one result per run"), (eval_doc(), {"runs": 2}, "one result per run"),
    (eval_doc(runs="x"), {}, "one result per run"),
    (eval_doc(runs=[run_doc(extra={})]), {}, "known keys"),
    (eval_doc(runs=[run_doc(metrics={"other": 1})]), {}, "primary"),
    (eval_doc(runs=[run_doc(metrics={"Accuracy": 1})]), {}, "metrics"),
    (eval_doc(runs=[run_doc(metrics={"accuracy": True})]), {}, "metrics"),
    (eval_doc(runs=[run_doc(metrics={"accuracy": 2e9})]), {}, "metrics"),
    (eval_doc(runs=[run_doc(metrics={f"m{i}": 1 for i in range(65)})]), {}, "metrics"),
    (eval_doc(runs=[run_doc(slices={"a b": 1})]), {}, "slices"),
    (eval_doc(runs=[run_doc(checks={"ok": 1})]), {}, "checks"), (eval_doc(runs=[run_doc(checks=[])]), {}, "checks"),
    (eval_doc(runs=[run_doc(items={})]), {}, "items"),
    (eval_doc(runs=[run_doc(items={"day-1": {"score": 1, "pass": True}})]), {}, "sha256"),
    (eval_doc(runs=[run_doc(items={I1: {"score": 1}})]), {}, "sha256"),
    (eval_doc(runs=[run_doc(items={I1: {"score": 1, "pass": 1}})]), {}, "sha256"),
    (eval_doc(runs=[run_doc(items={I1: {"score": 2e6, "pass": True}})]), {}, "sha256"),
    (eval_doc(runs=[run_doc(items={I1: {"score": 1, "pass": True, "text": "x"}})]), {}, "sha256"),
    (eval_doc(), {"items": 3}, "number of items"),
    (eval_doc(runs=[run_doc(), run_doc(items={I1: {"score": 1, "pass": True}})]), {"runs": 2}, "different items"),
    (eval_doc(), {"split": "test"}, "unknown split"), (eval_doc(), {"runs": 6}, "unknown split"),
])
def test_eval_file_refusals(doc, kw, words):
    with pytest.raises(LoopError, match=words):
        read(doc, **kw)


def test_eval_file_raw_refusals():
    for raw in (b"{", b"[]", b'{"format": 1, "format": 1}', b'{"cost_usd": NaN}', b"\xff"):
        with pytest.raises(LoopError):
            loops.read_eval_file(raw, split="dev", primary="accuracy")
    with pytest.raises(LoopError, match="too large"):
        loops.read_eval_file(b" " * (loops.MAX_EVAL_BYTES + 1), split="dev", primary="accuracy")


# --- gates: scope, tamper, repeat, budget, rung, hard checks ---------------------------------------------------------------
@pytest.mark.parametrize("paths, ok", [
    (["harness/README.md"], True), (["harness/skills/a.md", "harness/b.md"], True), ([], True),
    (["harness/a.md", "loop.json"], False), (["immutable/eval.py"], False), (["harness"], False), (["harness/"], False),
    (["Harness/a.md"], False), (["harnessx/a.md"], False), (["data/train/q.json"], False), ([".gitattributes"], False),
])
def test_gate_scope(paths, ok):
    result = loop_gates.gate_scope(paths, new_modes=["100644"] * len(paths))
    assert result.passed is ok and result.gate == "scope"
    if not ok:
        assert result.reason == "Edited files outside harness/"


def test_gate_scope_needs_the_new_modes():
    with pytest.raises(TypeError):
        loop_gates.gate_scope(["harness/a.md"])  # review L2: no silent default that skips the link check


@pytest.mark.parametrize("path, ok", [
    ("harness/.claude/settings.json", False), ("harness/.claude", False), ("harness/skills/.claude/x.md", False),
    ("harness/skills/.Claude/settings.local.json", False), ("harness/.CLAUDE/a", False),
    ("harness/claude.md", True), ("harness/.claude.md", True), ("harness/my.claude/a.md", True),
    ("harness/skills/claude/a.md", True),
])
def test_gate_scope_refuses_claude_settings_inside_harness(path, ok):
    result = loop_gates.gate_scope([path], new_modes=["100644"])
    assert result.passed is ok
    if not ok:
        assert result.reason == "Added Claude settings inside harness/"


def test_gate_scope_refuses_a_link_or_submodule_inside_harness():
    ok = loop_gates.gate_scope(["harness/a.md", "harness/b.md"], new_modes=["100644", "000000"])
    assert ok.passed
    assert loop_gates.gate_scope(["harness/x"], new_modes=["100755"]).passed
    for mode in ("120000", "160000", "?"):
        result = loop_gates.gate_scope(["harness/link"], new_modes=[mode])
        assert (result.passed, result.reason) == (False, "Added a link or a submodule")


def test_eval_file_item_means_and_scores():
    ev = read(eval_doc(runs=[run_doc(), run_doc(items={I1: {"score": 1, "pass": True}, I2: {"score": 1, "pass": True}})]),
              runs=2)
    assert ev.item_means() == [0.5, 1.0]
    assert ev.item_scores(1) == {I1: 1.0, I2: 1.0} and ev.item_passes() == {I1: True, I2: False}


def test_a_non_finite_value_reads_as_plain_words():
    result = loop_gates.gate_noise_floor(items(0, 1), items(0, float("nan")), [0.5] * 3, dev_items=4, margin=0.02,
                                    direction="max")
    assert result.reason == "Could not judge: an item value is not a finite number"


def test_gate_tamper():
    assert loop_gates.gate_tamper(H, H).passed
    for other in (None, "c" * 64, H.upper()):
        result = loop_gates.gate_tamper(other, H)
        assert not result.passed and result.reason == "Grader files changed"
    with pytest.raises(LoopError):
        loop_gates.gate_tamper(H, "short")


def test_gate_repeat_skips_a_seen_version_without_counting_it():
    result = loop_gates.gate_repeat(H, {H: 4, "c" * 64: 2})
    assert (result.passed, result.skipped, result.reason) == (False, True, "Same as version 4: skipped")
    fresh = loop_gates.gate_repeat("d" * 64, {H: 4})
    assert fresh.passed and not fresh.skipped


@pytest.mark.parametrize("data, want", [
    (b"", (0, 0)), (b"a", (1, 1)), (b"a\n", (1, 1)), (b"a\nbb", (2, 2)), (b"a\r\nbbb\r\n", (2, 3)), (b"\n\n", (2, 0)),
])
def test_count_lines(data, want):
    assert loops.count_lines(data) == want


@pytest.mark.parametrize("counts, ok, reason", [
    ({"a.md": (400, 10), "b.md": (400, 10), "c.md": (400, 10), "d.md": (300, 10)}, True,
     "Within the size budget (1,500 of 1,500 lines)"),
    ({f"f{i}.md": (400, 10) for i in range(4)} | {"x.md": (12, 1)}, False,
     "Too long: over the size budget (1,612 of 1,500 lines)"),
    ({"a.md": (401, 10)}, False, "Too long: over the size budget (one file has 401 of 400 lines)"),
    ({"a.md": (5, 2000)}, True, "Within the size budget (5 of 1,500 lines)"),
    ({"a.md": (5, 2001)}, False, "Too long: a line is over 2,000 characters"),
    ({}, True, "Within the size budget (0 of 1,500 lines)"),
])
def test_gate_budget(counts, ok, reason):
    for rung in ("5A", "5B"):
        result = loop_gates.gate_budget(counts, 400, 1500, 200, rung=rung)
        assert (result.passed, result.reason) == (ok, reason if rung == "5B" or ok or "one file" in reason or
                                                  "a line" in reason else loop_gates.LIBRARY_FULL)


def test_gate_budget_counts_files():
    many = {f"skills/s{i:04}.md": (1, 1) for i in range(1401)}
    result = loop_gates.gate_budget(many, 400, 5000, 200, rung="5B")
    assert (result.passed, result.reason) == (False, "Too many files: 1,401 of 200")
    assert result.numbers["files"] == 1401
    just = {f"s{i}.md": (1, 1) for i in range(200)}
    assert loop_gates.gate_budget(just, 400, 1500, 200, rung="5B").passed
    one_more = just | {"x.md": (1, 1)}
    assert loop_gates.gate_budget(one_more, 400, 1500, 200, rung="5B").reason == "Too many files: 201 of 200"
    assert loop_gates.gate_budget(one_more, 400, 1500, 201, rung="5B").passed


def test_on_rung_5a_a_full_library_says_to_switch_to_5b():
    assert loop_gates.LIBRARY_FULL == "Skill library is full: switch this loop to 5B to merge or remove skills"
    files = loop_gates.gate_budget({f"s{i}.md": (1, 1) for i in range(201)}, 400, 1500, 200, rung="5A")
    total = loop_gates.gate_budget({f"s{i}.md": (400, 1) for i in range(4)}, 400, 1500, 200, rung="5A")
    assert (files.passed, files.reason) == (False, loop_gates.LIBRARY_FULL)
    assert (total.passed, total.reason) == (False, loop_gates.LIBRARY_FULL)
    big_file = loop_gates.gate_budget({"a.md": (401, 1)}, 400, 1500, 200, rung="5A")  # a new file can be made smaller
    assert big_file.reason == "Too long: over the size budget (one file has 401 of 400 lines)"
    with pytest.raises(LoopError):
        loop_gates.gate_budget({}, 400, 1500, 200, rung="5C")


def test_harness_line_counts_reads_the_folder(tmp_path):
    (tmp_path / "skills").mkdir()
    (tmp_path / "README.md").write_bytes(b"a\nb\n")
    (tmp_path / "skills" / "x.md").write_bytes(b"c" * 30)
    assert loops.harness_line_counts(tmp_path) == {"README.md": (2, 1), "skills/x.md": (1, 30)}


@pytest.mark.parametrize("entries, ok", [
    ([("A", "harness/skills/new.md")], True), ([("A", "harness/skills/a/b.md"), ("A", "harness/skills/c.md")], True),
    ([("M", "harness/skills/old.md")], False), ([("D", "harness/skills/old.md")], False),
    ([("A", "harness/skills/new.md"), ("M", "harness/README.md")], False), ([("A", "harness/new.md")], False),
    ([("A", "harness/skills/")], False), ([("T", "harness/skills/x.md")], False), ([], False),
])
def test_gate_rung_5a_is_add_only_under_skills(entries, ok):
    result = loop_gates.gate_rung_5a(entries)
    assert result.passed is ok and result.gate == "rung"
    if not ok:
        assert result.reason == "Skill library is add-only"


@pytest.mark.parametrize("numstat, ok, reason", [
    ([(20, 20, "harness/a.md")], True, "Patch within the limit: 40 of 40 changed lines (added + removed)"),
    ([(21, 20, "harness/a.md")], False, "Patch too big: 41 of 40 changed lines (added + removed)"),
    ([(30, 3, "harness/a.md"), (25, 5, "harness/b.md")], False, "Patch too big: 63 of 40 changed lines (added + removed)"),
    ([(None, None, "harness/x.bin")], False, "Patch too big: a binary file (the limit is 40 changed lines)"),
    ([], True, "Patch within the limit: 0 of 40 changed lines (added + removed)"),
])
def test_gate_rung_5b_counts_added_plus_deleted(numstat, ok, reason):
    result = loop_gates.gate_rung_5b(numstat, 40)
    assert (result.passed, result.reason) == (ok, reason)


def test_gate_rung_dispatches_on_the_loops_rung():
    a, b = parse(spec_doc(rung="5A")), parse(spec_doc(rung="5B", budgets={"max_patch_lines": 5}))
    assert loop_gates.gate_rung(a, [("A", "harness/skills/x.md")], [(99, 0, "harness/skills/x.md")]).passed
    assert not loop_gates.gate_rung(b, [("A", "harness/skills/x.md")], [(6, 0, "harness/skills/x.md")]).passed
    assert loop_gates.gate_rung(b, [("M", "harness/a.md")], [(5, 0, "harness/a.md")]).passed


def test_gate_hard_checks():
    assert loop_gates.gate_hard_checks([{"a": True}, {"b": True}]).passed
    assert loop_gates.gate_hard_checks([]).passed
    one = loop_gates.gate_hard_checks([{"no_double_booking": False, "ok": True}])
    assert (one.passed, one.reason) == (False, "It broke the rule 'no double booking'")
    across = loop_gates.gate_hard_checks([{"deadlines_respected": True}, {"deadlines_respected": False, "z_last": False}])
    assert (across.passed, across.reason) == (False, "It broke the rule 'deadlines respected' (and 1 more)")


# --- the noise floor (plan §7, review M6, restated in C4's fix round) ------------------------------------------------------
def items(*values) -> dict:
    return {f"{i:064x}": v for i, v in enumerate(values)}


def reference_bar(parent, candidate, reruns, margin, dev_items, direction="max"):
    """The planner's formula, written out independently: bar = max(margin, 2σ), σ = sqrt(SE² + 2·(σ_run·√(n_dev/n))²)."""
    sign = 1 if direction == "max" else -1
    d = [sign * (candidate[k] - parent[k]) for k in parent]
    se = statistics.stdev(d) / math.sqrt(len(d))
    scaled = statistics.stdev(reruns) * math.sqrt(dev_items / len(d))
    return statistics.fmean(d), max(margin, 2 * math.sqrt(se ** 2 + 2 * scaled ** 2))


def test_noise_floor_is_exactly_the_planners_formula():
    parent, cand = items(0, 0, 1, 1, 0.5), items(1, 0, 1, 1, 0.75)
    reruns = [0.40, 0.46, 0.43]  # sd 0.03
    nf = loop_gates.noise_floor(parent, cand, reruns, dev_items=20, margin=0.02, direction="max")
    d = [1, 0, 0, 0, 0.25]
    se = statistics.stdev(d) / math.sqrt(5)
    scaled = 0.03 * math.sqrt(20 / 5)  # 0.06: the check set's spread moved to the unseen set's size
    assert nf.improvement == pytest.approx(0.25) and nf.se_items == pytest.approx(se)
    assert nf.sigma_run == pytest.approx(0.03) and nf.sigma_scaled == pytest.approx(scaled)
    assert nf.sigma == pytest.approx(math.sqrt(se ** 2 + 2 * scaled ** 2)) and nf.k == 3 and nf.items == 5
    assert nf.bar == pytest.approx(2 * math.sqrt(se ** 2 + 2 * scaled ** 2))


def test_the_run_spread_is_scaled_by_the_square_root_of_the_item_ratio_and_counted_twice():
    parent, cand = items(0, 0, 0, 0), items(0.1, 0.1, 0.1, 0.1)  # SE_items = 0: only the run term is left
    reruns = [0.4, 0.6]  # sd = sqrt(0.02)
    sd = statistics.stdev(reruns)
    for dev_items in (1, 4, 16, 100):
        nf = loop_gates.noise_floor(parent, cand, reruns, dev_items=dev_items, margin=0.001, direction="max")
        assert nf.se_items == 0 and nf.sigma_scaled == pytest.approx(sd * math.sqrt(dev_items / 4))
        assert nf.sigma == pytest.approx(math.sqrt(2) * nf.sigma_scaled)  # the factor 2: both unseen scores are 1 run
        assert nf.bar == pytest.approx(2 * math.sqrt(2) * sd * math.sqrt(dev_items / 4))


def test_the_margin_and_twice_sigma_meet_exactly_at_the_edge():
    parent, cand = items(0, 0, 0, 0), items(0.25, 0.25, 0.25, 0.25)
    reruns = [0.5, 0.52, 0.51]
    two_sigma = 2 * loop_gates.noise_floor(parent, cand, reruns, dev_items=4, margin=1e-6, direction="max").sigma
    at = loop_gates.noise_floor(parent, cand, reruns, dev_items=4, margin=two_sigma, direction="max")
    assert at.bar == two_sigma == 2 * at.sigma  # margin == 2σ: the same bar either way
    above = math.nextafter(two_sigma, math.inf)
    assert loop_gates.noise_floor(parent, cand, reruns, dev_items=4, margin=above, direction="max").bar == above
    below = math.nextafter(two_sigma, 0)
    assert loop_gates.noise_floor(parent, cand, reruns, dev_items=4, margin=below, direction="max").bar == two_sigma
    edge = loop_gates.gate_noise_floor(items(0, 0), items(two_sigma, two_sigma), [0.5, 0.5], dev_items=4,
                                  margin=two_sigma, direction="max")
    assert edge.numbers["bar"] == two_sigma and not edge.passed  # an improvement equal to the bar is not enough


def test_a_tiny_sigma_picks_the_fixed_margin_with_no_floor_on_the_run_spread():
    parent, cand = items(0.5, 0.5, 0.5), items(0.6, 0.6, 0.6)  # ties: every paired difference equal, SE_items = 0
    for reruns in ([0.5, 0.5, 0.5], [0.5, 0.5000001, 0.5]):
        nf = loop_gates.noise_floor(parent, cand, reruns, dev_items=3, margin=0.02, direction="max")
        assert nf.se_items == pytest.approx(0, abs=1e-12) and nf.sigma_run < 1e-6  # no floor at margin / 2
        assert nf.bar == 0.02
    assert loop_gates.noise_floor(parent, cand, [0.5, 0.5, 0.5], dev_items=3, margin=0.1, direction="max").bar == 0.1
    two = loop_gates.noise_floor(items(0, 0), items(0.1, 0.1), [0.4, 0.6], dev_items=2, margin=0.02, direction="max")
    assert two.k == 2 and two.bar == pytest.approx(2 * math.sqrt(2) * statistics.stdev([0.4, 0.6]))  # K = 2 allowed


def test_direction_min_counts_a_drop_as_the_improvement():
    parent, cand = items(10, 12, 11), items(9, 11, 10.5)
    up = loop_gates.noise_floor(parent, cand, [11, 11.2, 10.9], dev_items=3, margin=0.02, direction="min")
    assert up.improvement == pytest.approx(5 / 6)
    down = loop_gates.noise_floor(parent, cand, [11, 11.2, 10.9], dev_items=3, margin=0.02, direction="max")
    assert down.improvement == pytest.approx(-5 / 6) and down.bar == pytest.approx(up.bar)


def test_paired_differences_are_paired_by_item_not_by_order():
    for parent, cand in (({"a" * 64: 0.0, "b" * 64: 1.0}, {"b" * 64: 1.0, "a" * 64: 0.5}),
                         ({"b" * 64: 1.0, "a" * 64: 0.0}, {"a" * 64: 0.5, "b" * 64: 1.0})):  # insertion orders differ
        nf = loop_gates.noise_floor(parent, cand, [0.5, 0.5, 0.5], dev_items=2, margin=0.02, direction="max")
        assert nf.improvement == pytest.approx(0.25) and nf.se_items == pytest.approx(0.25)  # diffs (0.5, 0)


@pytest.mark.parametrize("parent, cand, reruns, kw, words", [
    (items(0, 1), items(0, 1), [0.5], {}, "two re-runs"),
    (items(0, 1), items(0, 1), [], {}, "two re-runs"),
    (items(0), items(1), [0.5, 0.5], {}, "two items"),
    (items(0, 1), items(0, 1, 1), [0.5, 0.5], {}, "different items"),
    (items(0, 1), items(0, float("nan")), [0.5, 0.5], {}, "finite"),
    (items(0, 1), items(0, 1), [0.5, float("inf")], {}, "finite"),
    (items(0, 1), items(0, True), [0.5, 0.5], {}, "finite"),
    (items(0, 1), items(0, 1), [0.5, 0.5], {"direction": "up"}, "direction"),
    (items(0, 1), items(0, 1), [0.5, 0.5], {"margin": 0}, "margin"),
    (items(0, 1), items(0, 1), [0.5, 0.5], {"dev_items": 0}, "check item count"),
    (items(0, 1), items(0, 1), [0.5, 0.5], {"dev_items": True}, "check item count"),
    (items(0, 1), items(0, 1), [0.5, 0.5], {"dev_items": 4.0}, "check item count"),
])
def test_noise_floor_refusals(parent, cand, reruns, kw, words):
    args = {"dev_items": 4, "margin": 0.02, "direction": "max", **kw}
    with pytest.raises(LoopError, match=words):
        loop_gates.noise_floor(parent, cand, reruns, **args)


def test_gate_noise_floor_reasons():
    parent = items(*([0.0] * 10))
    calm = [0.5, 0.5, 0.5]  # no run-to-run spread, ties: the bar is the fixed margin
    win = loop_gates.gate_noise_floor(parent, items(*([0.1] * 10)), calm, dev_items=10, margin=0.02, direction="max")
    assert win.passed and win.reason == "Better by 0.100, more than the noise (0.020)"
    assert win.numbers["bar"] == 0.02 and set(win.numbers) == {"improvement", "bar", "se_items", "sigma_run",
                                                               "sigma_scaled", "sigma", "k", "items",
                                                               "repeats"}  # RG: R
    small = loop_gates.gate_noise_floor(parent, items(*([0.01] * 10)), calm, dev_items=10, margin=0.02, direction="max")
    assert not small.passed and small.reason == "Better by 0.010: within noise (0.020)"
    worse = loop_gates.gate_noise_floor(parent, items(*([-0.1] * 10)), calm, dev_items=10, margin=0.02, direction="max")
    assert not worse.passed and worse.reason == "Not better: within noise (0.020)"
    same = loop_gates.gate_noise_floor(parent, parent, calm, dev_items=10, margin=0.02, direction="max")
    assert not same.passed and same.reason.startswith("Not better")
    noisy = loop_gates.gate_noise_floor(parent, items(*([0.1] * 10)), [0.4, 0.5, 0.6], dev_items=10, margin=0.02,
                                   direction="max")
    assert not noisy.passed and noisy.reason == "Better by 0.100: within noise (0.283)"  # 2·√2·0.1
    broken = loop_gates.gate_noise_floor(parent, items(0.1), calm, dev_items=10, margin=0.02, direction="max")
    assert not broken.passed and broken.reason == "Could not judge: the two versions were scored on different items"


def test_gate_noise_floor_passes_only_strictly_above_the_bar(monkeypatch):
    def fixed(improvement, bar):
        return lambda *a, **k: loop_gates.NoiseFloor(improvement, 0.0, 0.01, 0.01, 0.01, 3, bar, 10)
    monkeypatch.setattr(loop_gates, "noise_floor", fixed(0.05, 0.05))
    assert not loop_gates.gate_noise_floor({}, {}, [], dev_items=4, margin=0.02, direction="max").passed
    monkeypatch.setattr(loop_gates, "noise_floor", fixed(0.0500001, 0.05))
    assert loop_gates.gate_noise_floor({}, {}, [], dev_items=4, margin=0.02, direction="max").passed


def test_a_noisy_parent_raises_the_bar_so_a_lucky_gain_is_within_noise():
    parent, cand = items(*([0.5] * 12)), items(*([0.55] * 12))  # +0.05 on every unseen item
    calm = loop_gates.gate_noise_floor(parent, cand, [0.50, 0.50, 0.51], dev_items=12, margin=0.02, direction="max")
    noisy = loop_gates.gate_noise_floor(parent, cand, [0.40, 0.50, 0.60], dev_items=12, margin=0.02, direction="max")
    assert calm.passed and not noisy.passed


score_st = st.floats(min_value=0, max_value=1, allow_nan=False)


@settings(max_examples=80, deadline=None)
@given(pairs=st.lists(st.tuples(score_st, score_st), min_size=2, max_size=30),
       reruns=st.lists(score_st, min_size=2, max_size=5), margin=st.floats(0.001, 0.5),
       dev_items=st.integers(1, 60))
def test_noise_floor_properties(pairs, reruns, margin, dev_items):
    parent = items(*(p for p, _ in pairs))
    cand = items(*(c for _, c in pairs))
    nf = loop_gates.noise_floor(parent, cand, reruns, dev_items=dev_items, margin=margin, direction="max")
    improvement, bar = reference_bar(parent, cand, reruns, margin, dev_items)
    assert nf.improvement == pytest.approx(improvement, abs=1e-12) and nf.bar == pytest.approx(bar, rel=1e-9)
    assert nf.bar >= margin and nf.bar >= 2 * nf.sigma * (1 - 1e-12)
    swapped = loop_gates.noise_floor(cand, parent, reruns, dev_items=dev_items, margin=margin, direction="max")
    assert swapped.improvement == pytest.approx(-nf.improvement, abs=1e-12) and swapped.bar == pytest.approx(nf.bar)
    as_min = loop_gates.noise_floor(parent, cand, reruns, dev_items=dev_items, margin=margin, direction="min")
    assert as_min.improvement == pytest.approx(-nf.improvement, abs=1e-12)
    wider = loop_gates.noise_floor(parent, cand, [r * 3 for r in reruns], dev_items=dev_items, margin=margin,
                              direction="max")
    assert wider.bar >= nf.bar * (1 - 1e-12)  # a wider run-to-run spread never lowers the bar
    more = loop_gates.noise_floor(parent, cand, reruns, dev_items=dev_items + 1, margin=margin, direction="max")
    assert more.bar >= nf.bar * (1 - 1e-12)  # the same spread over more check items means noisier runs


# --- the item check (plan §7, review M7; the flip rate is per pair of runs, C4's fix round) ----------------------------------
def passes(*values) -> dict:
    return {f"{i:064x}": v for i, v in enumerate(values)}


def test_flip_rate_is_per_pair_of_runs():
    runs = [passes(True, True, False, False), passes(True, False, False, True), passes(True, True, False, False)]
    assert loop_gates.flip_counts(runs) == (4, 12)  # pairs (1,2): 2 flips, (1,3): 0, (2,3): 2; 3 pairs × 4 items
    assert loop_gates.flip_rate(runs) == 1 / 3  # (counting "differs anywhere" would say 2 of 4)
    assert loop_gates.flip_counts([passes(True, False), passes(False, True)]) == (2, 2)
    assert loop_gates.flip_counts([passes(True, False)] * 3) == (0, 6) and loop_gates.flip_rate([passes(True, False)] * 3) == 0.0
    four = [passes(True), passes(False), passes(True), passes(False)]  # 6 pairs, 4 of them differ
    assert loop_gates.flip_counts(four) == (4, 6)
    assert loop_gates.flip_counts([passes(1, 0), passes(True, False)]) == (0, 2)  # read as pass / fail
    for bad in ([passes(True)], [passes(True), passes(True, False)], [{}, {}]):
        with pytest.raises(LoopError):
            loop_gates.flip_rate(bad)


@pytest.mark.parametrize("flips, comparisons, n, want", [
    (0, 4, 12, 1), (1, 25, 12, 1), (1, 8, 4, 1), (1, 8, 12, 2),  # 1.5 rounds up to 2
    (1, 4, 10, 3),  # 2.5 rounds up to 3 (Python's round() would give 2)
    (6, 25, 10, 2), (1, 2, 12, 6), (4, 4, 12, 12), (1, 2, 0, 1),
    (7, 10, 45, 32),  # review R3: exactly 31.5; the float form floor(0.7 * 45 + 0.5) gave 31
    (4, 12, 4, 1), (4, 12, 6, 2), (4, 12, 9, 3),  # 1.33 -> 1, exactly 2, exactly 3
    (1, 12, 17, 1), (1, 12, 18, 2),  # 1.4167 -> 1, exactly 1.5 -> 2
    (5, 12, 3, 1), (6, 12, 3, 2),  # 1.25 -> 1, exactly 1.5 -> 2
])
def test_item_allowance_is_max_one_round_half_up(flips, comparisons, n, want):
    assert loop_gates.item_allowance(flips, comparisons, n) == want


def test_item_allowance_matches_exact_rational_rounding():
    from fractions import Fraction
    for comparisons in range(1, 31):
        for flips in range(comparisons + 1):
            for n in range(31):
                assert loop_gates.item_allowance(flips, comparisons, n) == max(1, int(Fraction(flips * n, comparisons)
                                                                                 + Fraction(1, 2)))


def test_item_allowance_refuses_out_of_range_input():
    for f, c, n in ((-1, 4, 4), (5, 4, 4), (0, 0, 4), (1, 4, -1), (1, 4, 2.0), (True, 4, 3), (1.0, 4, 3)):
        with pytest.raises(LoopError):
            loop_gates.item_allowance(f, c, n)


def test_gate_item_check():
    calm = [passes(True, True, False, False)] * 3  # no flips: the allowance is 1
    parent = passes(True, True, True, False)
    one = loop_gates.gate_item_check(parent, passes(True, True, False, True), calm, noun="task", noun_plural="tasks")
    assert one.passed and one.reason == "Broke 1 task that used to pass (allowed 1)"
    three = loop_gates.gate_item_check(parent, passes(False, False, False, True), calm, noun="task", noun_plural="tasks")
    assert not three.passed and three.reason == "Broke 3 tasks that used to pass"
    flippy = [passes(True, True, False, False), passes(False, False, True, True), passes(True, True, False, False)]
    allowed = loop_gates.gate_item_check(parent, passes(False, False, False, True), flippy, noun="task", noun_plural="tasks")
    assert allowed.passed and allowed.numbers == {"broke": 3, "allowance": 3}  # 8 of 12 → 2.67 of 4 → 3
    none = loop_gates.gate_item_check(parent, parent, calm, noun="day", noun_plural="days")
    assert none.passed and none.reason == "Broke 0 days that used to pass (allowed 1)"
    gained = loop_gates.gate_item_check(passes(False, False), passes(True, True), calm[:1] * 2, noun="day", noun_plural="days")
    assert gained.passed and gained.numbers["broke"] == 0


def test_the_item_check_counts_flips_per_pair_not_per_item():
    parent = passes(True, True, True, True)
    runs = [passes(True, True, False, False), passes(True, False, False, True), passes(True, True, False, False)]
    broke_two = passes(False, False, True, True)  # per pair: 4 / 12 × 4 = 1.33 → 1; per item it would be 2
    result = loop_gates.gate_item_check(parent, broke_two, runs, noun="day", noun_plural="days")
    assert (result.passed, result.reason, result.numbers["allowance"]) == (False, "Broke 2 days that used to pass", 1)
    half = [passes(True, True, False, False), passes(False, False, False, False)]  # 2 of 4 → 2 of 4 unseen
    assert loop_gates.gate_item_check(parent, broke_two, half, noun="day", noun_plural="days").passed
    broke_three = passes(False, False, False, True)
    assert not loop_gates.gate_item_check(parent, broke_three, half, noun="day", noun_plural="days").passed


def test_gate_item_check_fails_closed_on_mismatched_items():
    calm = [passes(True, False)] * 3
    for parent, cand, runs in ((passes(True, True), passes(True), calm), ({}, {}, calm),
                               (passes(True, True), passes(True, True), calm[:1]),
                               (passes(True, True), passes(True, True), [passes(True, False), passes(True)])):
        result = loop_gates.gate_item_check(parent, cand, runs, noun="day", noun_plural="days")
        assert not result.passed and result.reason.startswith("Could not judge")


def test_item_check_applies_to_rung_5b_only_and_the_order_is_the_plans():
    assert loop_gates.ITEM_CHECK_RUNGS == {"5B"}
    assert loop_gates.GATE_ORDER == ("scope", "tamper", "repeat", "budget", "rung", "hard_checks", "noise_floor", "paired",
                                "item_check", "cost_quality", "slice_guard")  # RG: paired right after the noise floor
    # (5.2 D5: the cost and quality rule and the slice guard, after the noise floor and before the card)
    assert loop_gates.PRE_GATES == ("scope", "tamper", "repeat", "budget", "rung")


def test_no_reason_names_a_split_by_its_technical_name():
    parent, calm = passes(True, True, True, False), [passes(True, True, False, False)] * 3
    results = [
        loop_gates.gate_scope(["loop.json"], new_modes=[]), loop_gates.gate_scope(["harness/a"], new_modes=[]),
        loop_gates.gate_scope(["harness/.claude/x"], new_modes=[]), loop_gates.gate_scope(["harness/a"], new_modes=["120000"]),
        loop_gates.gate_tamper(None, H), loop_gates.gate_tamper(H, H), loop_gates.gate_repeat(H, {H: 3}), loop_gates.gate_repeat(H, {}),
        loop_gates.gate_budget({"a": (2000, 1)}, 400, 1500, 200, rung="5B"),
        loop_gates.gate_budget({"a": (1, 1)}, 400, 1500, 200, rung="5B"),
        loop_gates.gate_budget({"a": (1, 1), "b": (1, 1)}, 400, 1500, 1, rung="5A"),
        loop_gates.gate_budget({"a": (1, 1), "b": (1, 1)}, 400, 1500, 1, rung="5B"),
        loop_gates.gate_rung_5a([("M", "x")]), loop_gates.gate_rung_5a([("A", "harness/skills/x")]),
        loop_gates.gate_rung_5b([(50, 0, "x")], 40), loop_gates.gate_rung_5b([(None, None, "x")], 40),
        loop_gates.gate_hard_checks([{"x": False}]),
        loop_gates.gate_noise_floor(items(0, 0), items(1, 1), [0.5] * 3, dev_items=4, margin=0.02, direction="max"),
        loop_gates.gate_noise_floor(items(0, 0), items(0), [0.5] * 3, dev_items=4, margin=0.02, direction="max"),
        loop_gates.gate_item_check(parent, passes(False, False, False, False), calm, noun="day", noun_plural="days"),
        loop_gates.gate_item_check(parent, {}, calm, noun="day", noun_plural="days"),
    ]
    for result in results:
        assert result.gate in loop_gates.GATE_ORDER
        assert not re.search(r"\b(train|dev|holdout|test set)\b", result.reason, re.IGNORECASE), result.reason
        assert "\n" not in result.reason and len(result.reason) <= 100


# --- the proposer's sparse checkout and rules (plan §5.3) ------------------------------------------------------------------
def test_sparse_patterns_and_allow_rules_are_the_plans():
    assert loops.SPARSE_PATTERNS == ("/*", "!/immutable/", "!/data/private/")
    assert loops.PROPOSER_ALLOW == ("Write(harness/**)", "Edit(harness/**)")  # C5b H1: reads only for the worktree, at spawn


LOOP_REPO = r"C:\Users\someone\Code Projects\mc-loop-calendar"
COLLECTOR = r"C:\Users\someone\AppData\Local\MissionControl\agents"  # core/agents/paths.py's default store
WORKTREE = r"C:\Users\someone\AppData\Local\MissionControl\worktrees\h-1\mc-abcd"
OTHER_WT = r"D:\wt\mc-1234"


def denied(tool, target, rules, cwd=OTHER_WT):
    return launcher.denied_write(tool, target, rules, cwd=cwd, home=r"C:\Users\someone")


def test_proposer_denies_cover_the_holdout_git_collector_and_main_checkout():
    rules = loops.proposer_denies(LOOP_REPO, COLLECTOR)
    assert all(launcher.TOOL_RULE_RX.fullmatch(r) for r in rules)
    assert len(rules) == len(set(rules))
    assert "Read(//C:/Users/someone/Code Projects/mc-loop-calendar/.git/**)" in rules
    assert "Read(//c/Users/someone/Code Projects/mc-loop-calendar/.git/**)" in rules
    for tool in loops.READ_TOOLS:
        assert denied(tool, OTHER_WT + r"\immutable\holdout\q01.json", rules)
        assert denied(tool, r"Z:\anywhere\immutable\eval.py", rules)
        assert denied(tool, OTHER_WT + r"\data\private\calendar.ics", rules)
        assert denied(tool, OTHER_WT + r"\.git", rules)
        assert denied(tool, LOOP_REPO + r"\.git\objects\pack\x.pack", rules)
        assert denied(tool, LOOP_REPO + r"\harness\README.md", rules)  # the main loop checkout
        assert denied(tool, COLLECTOR + r"\agents\state.json", rules)
        assert not denied(tool, OTHER_WT + r"\harness\README.md", rules)
        assert not denied(tool, OTHER_WT + r"\data\train\q01.json", rules)
        assert not denied(tool, OTHER_WT + r"\loop.json", rules)
    for tool in loops.WRITE_DENY_TOOLS:
        for target in ("loop.json", "driver.md", r"immutable\eval.py", r"data\train\q.json", r"data\private\x"):
            assert denied(tool, OTHER_WT + "\\" + target, rules), target
        # a bare name matches at any depth: a skill can't be called loop.json or driver.md (on the safe side)
        assert denied(tool, OTHER_WT + r"\harness\skills\driver.md", rules)
        assert not denied(tool, OTHER_WT + r"\harness\skills\new.md", rules)
        assert not denied(tool, OTHER_WT + r"\harness\data.md", rules)


def test_the_launchers_worktree_beside_the_collector_folder_stays_readable():
    """The collector's folder (MissionControl\\agents) is denied; the launcher's worktrees (MissionControl\\worktrees)
    are its siblings, so the proposer can still read its own worktree, but not the collector's store next to it."""
    rules = loops.proposer_denies(LOOP_REPO, COLLECTOR)
    assert not denied("Read", WORKTREE + r"\harness\README.md", rules, cwd=WORKTREE)
    assert denied("Read", WORKTREE + r"\immutable\eval.py", rules, cwd=WORKTREE)
    assert denied("Read", COLLECTOR + r"\events.jsonl", rules, cwd=WORKTREE)


@pytest.mark.parametrize("path", [r"C:\a(b)\loop", r"C:\it's\loop", r"C:\a,b", r"C:\a*b", r"C:\a[1]", "C:\\caf\u00e9",
                                  "C:\\" + "x" * 200])
def test_absolute_rule_specs_refuse_paths_a_rule_cannot_hold(path):
    with pytest.raises(LoopError):
        loops.absolute_rule_specs(path)


def test_absolute_rule_specs_forms():
    assert loops.absolute_rule_specs(r"C:\x\y") == ("//C:/x/y/**", "//c/x/y/**")
    assert loops.absolute_rule_specs("C:\\x\\y\\") == ("//C:/x/y/**", "//c/x/y/**")
