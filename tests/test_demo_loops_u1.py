"""Stage 5.2 U1: the demo server's lineage answer (docs/briefs/s5-2-u1-loop-history.md). The calendar repo's history is
shaped like real use (three runs, overlapping numbers, a shared start version, not-recorded fields, archived versions)
and in the collector's own shape: entries through lineage.entry_view, every field passing the record's own checks, the
whole answer passing the server's re-check. Synthetic demo state only; nothing is launched or read from disk but the
committed fixtures.
"""

import children
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import api, lineage, loop_wiring  # noqa: E402
from tools import demo_loops as dl  # noqa: E402

NOW = 2_000_000_000.0


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


def demo(now: float = NOW) -> tuple[dl.DemoLoops, Clock]:
    clock = Clock(now)
    return dl.DemoLoops(clock=clock), clock


def cal(d: dl.DemoLoops) -> dict:
    status, body = d.lineage({"repo": dl.REPO_CAL, "privacy": "off"})
    assert status == 200
    return body


def approved_run(d: dl.DemoLoops) -> str:
    return next(rid for rid, e in d.loops.items() if e.get("key") == "approved")


def test_every_entry_and_appearance_passes_the_records_own_field_checks():
    body = cal(demo()[0])
    for view in body["entries"]:
        fields = {k: view[k] for k in lineage.ENTRY if k in view}
        assert lineage._fields_ok(fields, lineage.ENTRY, optional=lineage.ENTRY_OPTIONAL), view["id"]
        assert view["appearances_total"] == len(view["appearances"])
        for a in view["appearances"]:
            stored = {k: v for k, v in a.items() if k != "run_ordinal"}  # (5.2 SF2: a view-only number, never stored)
            assert lineage._fields_ok(stored, lineage.APPEARANCE, optional=lineage.APPEARANCE_OPTIONAL), (view["id"], a)
            assert a["run_ordinal"] is None or (type(a["run_ordinal"]) is int and a["run_ordinal"] >= 1)


def test_the_answer_passes_the_servers_recheck_and_has_the_collectors_keys():
    body = cal(demo()[0])
    api._loop_json(body)  # raises on anything the server would refuse to serve
    assert set(body) == {"ok", "format", "repo", "readable", "history_incomplete", "entries", "same_rules", "active",
                         "next_number", "archives", "archived_count", "total_entries", "truncated"}
    assert body["total_entries"] == len(body["entries"]) == 41
    assert body["archived_count"] == sum(a["count"] for a in body["archives"]) > 0


def test_realistic_shape_three_runs_overlapping_numbers_and_a_shared_start():
    body = cal(demo()[0])
    entries = body["entries"]
    runs = {a["run_id"] for e in entries for a in e["appearances"]}
    assert len(runs) == 3
    numbers = [e["number"] for e in entries]
    assert len(set(numbers)) < len(numbers)  # two runs numbered from 1
    shared = [e for e in entries if len({a["run_id"] for a in e["appearances"]}) > 1]
    assert len(shared) == 1 and shared[0]["number"] == 1  # the earlier run and this run start from the same version
    nr = lineage.NOT_RECORDED
    assert any(e["edit"] == nr for e in entries) and any(e["parent_id"] == nr for e in entries)
    assert any(a["scores"] == nr for e in entries for a in e["appearances"])
    assert any(a["proposed_at"] == nr for e in entries for a in e["appearances"])
    assert {e["state"] for e in entries} >= {"active", "approved", "rejected", "retired", "candidate"}


def test_the_live_line_runs_from_the_migrated_run_through_the_start_version():
    body = cal(demo()[0])
    by_id = {e["id"]: e for e in body["entries"]}
    line, e = [], by_id[body["active"]]
    while e is not None:
        line.append(e["number"])
        parent = e["parent_id"]
        e = by_id.get(parent) if isinstance(parent, str) else None
    assert line == [1, 28, 21, 13, 6, 1]  # the live start version, then the migrated run's approved line


def test_newest_first_as_the_collector_serves_them():
    body = cal(demo()[0])
    first, last = body["entries"][0], body["entries"][-1]
    assert first["appearances"][0]["number"] == 4 and first["source"] == "run"  # this run's newest try
    assert last["number"] == 1 and last["source"] == "migrated_run"


def test_states_follow_the_going_live_state_and_a_go_live_moves_them():
    d, _clock = demo()
    body = cal(d)
    promotion = d.detail(approved_run(d))["promotion"]
    assert body["active"] == promotion["active"]["id"]
    target = promotion["candidates"][0]["id"]
    status, prepared = d.prepare_promotion({"repo": dl.REPO_CAL, "action": "go_live", "target": target,
                                            "privacy": "off"})
    assert status == 200
    status, _ = d.commit_promotion({"prepare_id": prepared["prepare_id"], "nonce": prepared["nonce"],
                                    "signature": "c2ln"})
    assert status == 200
    after = cal(d)
    by_id = {e["id"]: e for e in after["entries"]}
    assert after["active"] == target and by_id[target]["state"] == "active"
    old = by_id[body["active"]]
    assert old["state"] == "retired" and old["was_active"] is True  # the superseded live version


def test_run_numbers_agree_with_the_ab_pickers():
    """The collector numbers runs the same way for the A/B pickers and the history (ab_options): this answer's runs,
    numbered by that rule, are the demo A/B view's runs for every version both show. The one exception is the start
    version both runs share: the collector names it by its oldest run (run 1), while the demo's A/B stand-in pins each
    version to one run (run 2 for this run's start); a demo-only difference, reported to the planner."""
    d, _clock = demo()
    body = cal(d)
    numbers = {e["id"]: e["number"] for e in body["entries"]}
    ruled = {o["id"]: o["run"] for o in loop_wiring.ab_options(body["entries"], numbers, "max")}
    shared = {e["id"] for e in body["entries"] if len({a["run_id"] for a in e["appearances"]}) > 1}
    shown = [o for o in d.detail(approved_run(d))["ab"]["options"] if o["id"] in ruled and o["id"] not in shared]
    assert len(shown) == 4
    for o in shown:
        assert ruled[o["id"]] == o["run"], o
    assert {o["run"] for o in shown} == {1, 2}
    assert [ruled[i] for i in shared] == [1]


def test_times_move_with_the_demo_clock():
    d, clock = demo()
    first = cal(d)
    clock.now += 3600
    later = cal(d)
    times = lambda b: [a["proposed_at"] for e in b["entries"] for a in e["appearances"]  # noqa: E731
                       if a["proposed_at"] != lineage.NOT_RECORDED]
    assert [t + 3600 for t in times(first)] == times(later)


def test_the_route_refuses_bad_requests_and_answers_an_empty_history_for_a_repo_without_one():
    d, _clock = demo()
    assert d.lineage({"repo": "h:0000000000000000", "privacy": "off"})[0] == 404
    assert d.lineage({"repo": dl.REPO_CAL, "privacy": "off", "extra": 1})[0] == 400
    assert d.lineage({"privacy": "off"})[0] == 400
    status, body = d.lineage({"repo": dl.REPO_PIPE, "privacy": "off"})
    assert status == 200 and body["entries"] == [] and body["active"] is None and body["readable"] is True
    api._loop_json(body)


def test_the_same_answer_at_every_privacy_level():
    d, _clock = demo()
    answers = [d.lineage({"repo": dl.REPO_CAL, "privacy": p})[1] for p in ("off", "semi", "full")]
    assert answers[0] == answers[1] == answers[2]


def test_the_vitest_copy_is_current():
    """frontend/src/loops/__fixtures__/lineage.json is the demo's answer after the go-live (`--write-lineage`)."""
    assert dl.LINEAGE_FIXTURE.read_text(encoding="utf-8") == dl.render_lineage()
    out = children.run([sys.executable, str(ROOT / "tools" / "demo_loops.py"), "--check-lineage"],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout


def test_the_vitest_copy_holds_a_superseded_live_version():
    body = dl.lineage_file(dl.load_fixtures())["lineage"]
    states = [(e["state"], e["was_active"]) for e in body["entries"]]
    assert ("retired", True) in states and ("active", True) in states
