"""Stage 5.2 LX3: the demo serves a loop shaped like real use (docs/briefs/s5-2-lx3-setup-fold.md; CLAUDE.md §3, tidy
and untidy test data). The approved fixture run's activity list also holds an earlier run: two runs, a setup phase each,
decisions between tries, overlapping version numbers, a restart, the cost cap reached, 30+ lines. Synthetic demo state
only: the runner's fixed sentences and detail keys, made-up numbers and ids; nothing is launched or read from disk but
the committed fixtures.
"""

import copy
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import loop_runner  # noqa: E402
from tools import demo_loops as dl  # noqa: E402

NOW = 2_000_000_000.0
DETAIL_KEY = re.compile(r"^[a-z][a-z_]{0,23}$")  # the page's feed schema (frontend/src/loops/api.ts feedLineSchema)


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


def approved(fixtures: dict) -> dict:
    return next(e for e in fixtures["loops"].values() if e.get("key") == "approved")


def served(demo: dl.DemoLoops) -> dict:
    rid = next(rid for rid, e in demo.loops.items() if e.get("key") == "approved")
    return demo.detail(rid)


def started(feed: list[dict]) -> list[int]:
    return [i for i, line in enumerate(feed) if isinstance(line["details"].get("run_id"), str)]


def test_the_vitest_copy_is_current():
    """realistic.json (the Vitest copy of the earlier run's lines) is what the demo builds from the committed fixtures."""
    assert dl.REALISTIC.read_text(encoding="utf-8") == dl.render_realistic()
    assert dl.main(["--check-realistic"]) == 0


def test_the_approved_run_serves_two_runs_newest_first_its_own_lines_first():
    demo = dl.DemoLoops(clock=Clock(NOW))
    feed = served(demo)["feed"]
    own = approved(dl.load_fixtures())["detail"]["feed"]
    assert len(feed) >= 30 and len(feed) <= loop_runner.MAX_FEED
    assert len(feed) == len(own) + len(dl._earlier_feed_lines())
    assert [line["text"] for line in feed[:len(own)]] == [line["text"] for line in own]  # its own run first (newest)
    times = [line["at"] for line in feed]
    assert times == sorted(times, reverse=True)
    starts = started(feed)
    assert starts == [len(own) - 1, len(feed) - 1]  # each run's Started line is its oldest


def test_the_earlier_run_started_before_and_ended_before_the_fixture_run():
    detail = approved(dl.load_fixtures())["detail"]
    earlier = dl.earlier_feed(detail["started_at"])
    assert earlier[-1]["at"] == detail["started_at"] - dl.EARLIER_RUN_AGE_S
    assert all(line["at"] < detail["started_at"] for line in earlier)


def test_shaped_like_real_use_setup_decisions_restart_cap_overlap():
    feed = served(dl.DemoLoops(clock=Clock(NOW)))["feed"]
    texts = [line["text"] for line in feed]
    reasons = [line["details"].get("reason") for line in feed]
    assert "cost_cap" in reasons and "iterations" in reasons  # a cap reached; a run done
    assert any(t.startswith("Running a check again: it was lost in a restart") for t in texts)
    assert any(t.startswith("Setting up crashed") for t in texts)
    assert any(t.startswith("You approved version") for t in texts)
    assert [line["details"].get("gate") for line in feed if line["details"].get("gate")] == \
        ["noise_floor", "check_score", "noise_floor"]  # rejected by the noise in both runs, by the check score once
    assert any(" crashed: " in t for t in texts)
    assert texts.count("Proposed version 2") == 2  # version numbers overlap across the two runs
    # a setup phase each: lines between every Started line and its run's first try line
    starts = started(feed)
    for s in starts:
        first_try = max(i for i in range(s) if isinstance(feed[i]["details"].get("iteration"), int)
                        and all(not isinstance(feed[k]["details"].get("iteration"), int) for k in range(i + 1, s)))
        assert s - first_try > 3, (s, first_try)


def test_every_line_has_the_runner_shape():
    """Detail keys and values the page's schema takes; reason codes and rules from the runner's own lists; the card
    names its run; the commits are the A/B pickers' own commits for the earlier run."""
    earlier = dl.earlier_feed(0.0)
    for line in earlier:
        assert len(line["text"]) <= 400
        for key, value in line["details"].items():
            assert DETAIL_KEY.match(key), key
            assert value is None or isinstance(value, (int, float, bool)) or len(value) <= 200
        if "gate" in line["details"]:
            assert line["details"]["gate"] in loop_runner.GATE_NAMES
            assert line["details"]["reason"] in loop_runner.REASON_LABELS
        if "card" in line["details"]:
            assert line["details"]["card"].startswith(dl.EARLIER_FEED_RUN_ID + ":")
        if "commit" in line["details"]:
            assert line["details"]["commit"] == dl.demo_commit(dl.EARLIER_RUN, line["details"]["version"])
    assert earlier[-1]["details"] == {"run_id": dl.EARLIER_FEED_RUN_ID}
    assert earlier[0]["details"]["reason"] == "cost_cap" and "cost_cap" in loop_runner.STOP_REASONS


def test_the_earlier_runs_lines_agree_with_its_versions_in_the_ab_pickers():
    """Version 2 scored 0.630 on check and went to the user, 3 crashed, 4 scored 0.660 and was rejected by the rules."""
    earlier = dl.earlier_feed(0.0)
    checks = {line["details"]["version"]: float(re.search(r" scored (\d\.\d{3}) ", line["text"]).group(1))
              for line in earlier if line["details"].get("split") == "check" and "version" in line["details"]}
    by_number = {n: (state, check, crashed) for n, state, check, crashed in dl.EARLIER_VERSIONS}
    assert checks == {n: c for n, (_s, c, _x) in by_number.items() if c is not None}
    crashed = {line["details"]["version"] for line in earlier
               if " crashed: " in line["text"] and "version" in line["details"]}  # (not the setup's crash)
    assert crashed == {n for n, (_s, _c, x) in by_number.items() if x}
    rejected = {line["details"]["version"] for line in earlier if "gate" in line["details"]}
    assert rejected == {n for n, (s, _c, x) in by_number.items() if s == "rejected" and not x}


def test_the_committed_fixtures_stay_tidy_and_reset_puts_the_realistic_loop_back():
    source = dl.load_fixtures()
    before = copy.deepcopy(source)
    demo = dl.DemoLoops(source, clock=Clock(NOW))
    assert source == before  # the Vitest fixtures (and the demo's source) are never changed
    others = {rid: e["detail"]["feed"] for rid, e in source["loops"].items() if e.get("key") != "approved"}
    assert {rid: e["detail"]["feed"] for rid, e in demo.loops.items() if rid in others} == others
    length = len(served(demo)["feed"])
    demo.reset()
    demo.reset()
    assert len(served(demo)["feed"]) == length  # added once per reset, never twice
