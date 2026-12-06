"""Stage 5.2 DR: a loop's own default repeats (docs/briefs/s5-2-dr-default-repeats.md).

`loop.json` may say `default_repeats` (1 to 3; absent: 1). A launch request that names no `repeats` takes it; one that
does still wins, range-checked as before. The pin answer carries it as the dialog's start, the options answer carries
it per repo, the room line uses it. The template says 2; every loop without the key stays at 1.
Tidy schema cases first, then the real wiring on temp copies of the template's toy loop (fake model, no cost).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.agents import launcher, loop_gates, loops
from core.agents import loop_wiring as W
from core.agents.loops import LoopError
from loop_wiring_harness import LH, commit, small_unseen
from test_loops_rg import BASE, spec_with

ROOT = Path(__file__).resolve().parent.parent
REFUSED = "The loop's default_repeats is not a whole number from 1 to 3."


@pytest.fixture
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- the schema ----------------------------------------------------------------------------------------------------------
def test_absent_means_one_and_the_bound_is_the_gates_max():
    assert "default_repeats" not in BASE and spec_with().default_repeats == 1
    assert loop_gates.MAX_REPEATS == loops.REPEATS_LIMIT == 3  # one value (loops defines it); the refusal's words say 3


@pytest.mark.parametrize("value", [1, 2, 3])
def test_one_to_three_are_accepted(value):
    got = spec_with(default_repeats=value).default_repeats
    assert got == value and type(got) is int


@pytest.mark.parametrize("value", [0, 4, -1, 1.5, 2.0, "2", None, True, False, [2], {"n": 2}, 10 ** 400],
                         ids=["zero", "four", "negative", "float", "whole float", "string", "null", "true", "false",
                              "list", "object", "huge"])
def test_every_other_value_is_refused_with_its_reason(value):
    with pytest.raises(LoopError) as refused:
        spec_with(default_repeats=value)
    assert str(refused.value) == REFUSED


def test_the_key_is_known_and_optional():
    assert "default_repeats" in loops.SPEC_KEYS and "default_repeats" in loops.SPEC_OPTIONAL


def test_the_template_says_two_and_still_parses():
    raw = (ROOT / "loop-template" / "loop.json").read_bytes()
    assert json.loads(raw)["default_repeats"] == 2 and loops.parse_loop_spec(raw).default_repeats == 2


# --- the launch, on the real wiring --------------------------------------------------------------------------------------
def _body(h, **over) -> dict:
    """A launch request that names no repeats (the harness's own body names 1), unless `over` says so."""
    b = h.body(**over)
    if "repeats" not in over:
        del b["repeats"]
    return b


def _set_default(h, value) -> str:
    """Commit `default_repeats` (or its absence: None) on this test's own copy of the toy loop."""
    spec = json.loads((h.loop / "loop.json").read_text(encoding="utf-8"))
    if value is None:
        spec.pop("default_repeats", None)
    else:
        spec["default_repeats"] = value
    return commit(h.loop, {"loop.json": json.dumps(spec, indent=2) + "\n"}, f"default repeats {value}")


def _signed(h, prepared) -> dict:
    return {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
            "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])}


def _lines(h, **over) -> list[str]:
    return h.wiring.prepare(_body(h, **over))["summary"].split("\n")


def _launch(h, **over) -> str:
    return h.wiring.commit(_signed(h, h.wiring.prepare(_body(h, **over))))["run_id"]


def _room(lines) -> str:
    return [x for x in lines if x.startswith("Looks at the unseen ")][0]


@pytest.mark.timeout(240)
def test_a_new_loop_from_the_template_launches_at_two_with_room_for_five_tries(tmp_path, _temp_home):
    h = LH(tmp_path)
    lines = _lines(h, iterations=1)
    assert _room(lines) == ("Looks at the unseen questions: 0 of 12 used under this grader; room for 5 tries at 2 runs per version.")
    assert any(x.startswith("Runs per version: 2 on the unseen questions") for x in lines)
    run_id = _launch(h, iterations=1)
    assert h.run(run_id).runner.s["run"]["repeats"] == 2
    h.wiring.stop({"run_id": run_id})


@pytest.mark.timeout(240)
def test_a_loop_without_the_key_launches_at_one_as_before(tmp_path, _temp_home):
    h = LH(tmp_path)
    _set_default(h, None)
    lines = _lines(h, iterations=1)
    assert _room(lines).endswith("room for 11 tries at 1 run per version.")  # 12 looks, setup's 1
    assert "Runs per version: 1 on the unseen questions" in lines
    run_id = _launch(h, iterations=1)
    assert h.run(run_id).runner.s["run"]["repeats"] == 1
    h.wiring.stop({"run_id": run_id})


@pytest.mark.timeout(240)
@pytest.mark.parametrize("default, asked", [(2, 1), (2, 3), (1, 3), (3, 1), (3, 2)])
def test_a_request_that_names_repeats_wins_over_the_loops_default(tmp_path, _temp_home, default, asked):
    h = LH(tmp_path)
    _set_default(h, default)
    assert f"at {asked} {'run' if asked == 1 else 'runs'} per version" in _room(_lines(h, iterations=1, repeats=asked))
    run_id = _launch(h, iterations=1, repeats=asked)
    assert h.run(run_id).runner.s["run"]["repeats"] == asked
    h.wiring.stop({"run_id": run_id})


@pytest.mark.timeout(240)
def test_a_bad_request_repeats_is_still_refused_whatever_the_default_is(tmp_path, _temp_home):
    h = LH(tmp_path)  # (default 2)
    for bad in (0, 4, True, "2", 2.0, None):
        with pytest.raises(launcher.LaunchError) as refused:
            h.wiring.prepare(h.body(repeats=bad))
        assert refused.value.error == "out of bounds", bad


@pytest.mark.timeout(240)
def test_the_pin_options_and_room_line_carry_the_default_before_any_summary(tmp_path, _temp_home):
    h = LH(tmp_path)
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["default_repeats"] == 2
    pin = h.wiring.pin({"repo": h.repo_id, "privacy": "semi"})
    assert pin["defaults"]["repeats"] == 2
    assert pin["unseen_room"]["lines"][0].endswith("room for 5 tries at 2 runs per version.")
    assert pin["unseen_room"]["tries"]["1"] == 11 and pin["unseen_room"]["tries"]["3"] == 3  # (every R, as before)
    _set_default(h, None)
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["default_repeats"] == 1
    pin = h.wiring.pin({"repo": h.repo_id, "privacy": "semi"})
    assert pin["defaults"]["repeats"] == 1 and "at 1 run per version" in pin["unseen_room"]["lines"][0]


@pytest.mark.timeout(240)
def test_an_unreadable_repo_has_no_default_to_show(tmp_path, _temp_home):
    h = LH(tmp_path)
    commit(h.loop, {"loop.json": "not json"}, "broken")
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["name"] is None and row["default_repeats"] == 1


@pytest.mark.timeout(240)
def test_room_for_one_two_repeat_try_still_launches_and_three_repeats_refuses(tmp_path, _temp_home):
    h = LH(tmp_path, start=False)
    small_unseen(h.loop, 4)  # a cap of 4 looks: the setup's 2 and one try's 2
    h.launcher.start()
    lines = _lines(h, iterations=1)  # default 2
    assert _room(lines) == ("Looks at the unseen questions: 0 of 4 used under this grader; room for 1 try at 2 runs per version.")
    _set_default(h, 3)
    with pytest.raises(launcher.LaunchError) as refused:
        h.wiring.prepare(_body(h, iterations=1))
    assert refused.value.error == "unseen used up"
    assert refused.value.message.endswith("needs 6). Nothing was started.")


# --- a second run reuses the first's start version, on the real 12-question template (FB review) ---------------------------
@pytest.mark.timeout(600)
def test_the_second_run_at_the_default_two_repeats_reuses_and_shows_the_extra_try(tmp_path, _temp_home):
    h = LH(tmp_path)  # the real 12-question template, default 2
    first = _launch(h, iterations=1)
    r1 = h.run(first)
    assert r1.runner.s["run"]["repeats"] == 2 and r1.runner.s["reused"] is False
    h.drive(first)
    if r1.runner.pending_card() is not None:
        h.decide(first)
    h.settle(first)
    assert h.wiring._holdout_looks(h.repo_id, r1.meta["pin_hash"]) == 4  # the setup's 2 runs and the try's 2
    lines = _lines(h, iterations=1)
    assert W.REUSE_WORDS in lines
    # 8 looks left, nothing spent on a setup: 4 tries (a setup that scores afresh would leave room for 3)
    assert _room(lines) == ("Looks at the unseen questions: 4 of 12 used under this grader; room for 4 tries at 2 runs per version.")
    second = _launch(h, iterations=1)
    h.drive(second, until=lambda: h.run(second).runner.s["phase"] in ("iterating", "stopped"))
    assert h.run(second).runner.s["run"]["repeats"] == 2 and h.run(second).runner.s["reused"] is True
    h.wiring.stop({"run_id": second})
