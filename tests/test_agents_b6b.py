"""Stage 4 B6b: the run tree on /api/agents/live (core/agents/api.py b6b_tree; docs/briefs/s4-b6b-tree.md, Draft 2).

The `tree` field: nodes (the board's runs, Older, the launches' runs and their ancestors) plus typed edges (subagent,
side_session, fork, resume, pipeline_next) and the pipelines with their steps, so the frontend builds the indented tree
and a later graph view can reuse the answer unchanged. Built per call (no cache), bounded (500 nodes, the board first),
masked like the board, cycle-safe on planted launch chains. Synthetic data only (tools/demo_agents.py builders).
"""

import gc
import json
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from core.agents import api, schema
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
MAIN, SUB = da.run_id("claude-code", 1), da.run_id("claude-code", 1, "agent01")
ROOT, FSUB, FSUB2, FSUB3 = (da.run_id("claude-code", n) for n in da.B6B_FAMILY)
SIDE = da.run_id("claude-code", da.B6B_SIDE)
S1, S2, S3, S4 = (da.run_id("claude-code", n) for n in da.B6B_STEPS)
IMPL, REVIEW, FIX, REVIEW2 = da.B6B_LAUNCHES
OLD_IDLE = da.run_id("claude-code", 7)
NODE_FIELDS = {"run_id", "kind", "model", "project", "project_masked", "project_hash", "title", "agent_type", "run_class",
               "assumed_model", "assumed_basis", "status", "pill", "waiting_for", "since", "seconds_in_status",
               "tokens_today", "link", "desktop_id", "stale", "pipeline_id", "step", "fix_round", "verdict",
               "background", "eta", "family"}  # 5.2 BG; 5.2 ETA; 5.2 FE


def at(**delta) -> str:
    return to_ts(NOW - timedelta(**delta))


def store_with(tmp_path, events, name="events.sqlite3"):
    path = tmp_path / name
    with Store(path, Salt.fixed()) as store:
        store.append(events)
    return path


def view_of(path, settings=None, clock=None):
    settings = settings if settings is not None else da.demo_settings()
    return api.AgentsView(path, clock=clock or (lambda: NOW), local_tz=timezone.utc,
                          load_agents_settings=lambda: settings)


@pytest.fixture
def demo(tmp_path):
    return view_of(store_with(tmp_path, da.all_demo_events(NOW)))


def tree_of(view, level="off", now=None):
    return api.live(view, level, now=now or NOW)["tree"]


def edges(tree):
    return {(e["from"], e["to"], e["kind"]) for e in tree["edges"]}


def nodes(tree):
    return {n["run_id"]: n for n in tree["nodes"]}


# --- the answer's shape -------------------------------------------------------------------------------------------------------
def test_the_tree_is_a_field_of_live_with_nodes_edges_pipelines_and_cut(demo):
    tree = tree_of(demo)
    assert set(tree) == {"nodes", "edges", "pipelines", "cut"}
    assert tree["cut"] == {"left_out": 0, "cycles": 0}
    for node in tree["nodes"]:
        assert set(node) == NODE_FIELDS, node["run_id"]  # Draft 2 L11: live's fields without children, plus four
    for edge in tree["edges"]:
        assert set(edge) == {"from", "to", "kind"} and edge["kind"] in api.EDGE_KINDS
        assert edge["from"] in nodes(tree) and edge["to"] in nodes(tree)  # never an edge to a node that is not served


def test_every_board_and_older_run_is_a_node_with_the_boards_own_fields(demo):
    live = api.live(demo, "off", now=NOW)
    served = nodes(live["tree"])

    def walk(runs):
        for run in runs:
            yield run
            yield from walk(run["children"])

    for run in [*walk(r for g in live["groups"] for r in g["runs"]), *live["older"]]:
        node = served[run["run_id"]]
        assert {k: v for k, v in run.items() if k != "children"} == {k: node[k] for k in run if k != "children"}


def test_a_node_has_at_most_one_tree_parent(demo):
    tree = tree_of(demo)
    family = [e["to"] for e in tree["edges"] if e["kind"] != "pipeline_next" and not
              (e["kind"] == "resume" and nodes(tree)[e["to"]]["link"] != "resume")]
    assert len(family) == len(set(family))


# --- each edge kind from the real events ----------------------------------------------------------------------------------------
def test_family_edges_come_from_the_resolved_links(demo):
    found = edges(tree_of(demo))
    assert {(MAIN, SUB, "subagent"), (ROOT, FSUB, "subagent"), (FSUB, FSUB2, "subagent"), (FSUB2, FSUB3, "subagent"),
            (ROOT, SIDE, "side_session")} <= found  # schema's side-session served as side_session (Draft 2 H3)


def test_pipeline_next_and_resume_edges_connect_the_launches_runs(demo):
    found = edges(tree_of(demo))
    assert {(S1, S2, "pipeline_next"), (S2, S3, "pipeline_next"), (S3, S4, "pipeline_next"), (S1, S3, "resume")} <= found


def test_a_fork_and_an_envelope_resume_and_a_desktop_side_session_are_family_edges(tmp_path):
    parent, fork, again, side = (da.run_id("claude-code", n) for n in (0x40, 0x41, 0x42, 0x43))
    events = [da.started(parent, at(minutes=30)), da.status(parent, at(minutes=5), "idle"),
              da.info(parent, at(minutes=30), da.demo_desktop_id(0x40)),
              da.started(fork, at(minutes=20), parent=parent, link="fork"), da.status(fork, at(minutes=4), "idle"),
              da.started(again, at(minutes=10), parent=parent, link="resume"), da.status(again, at(minutes=3), "idle"),
              da.status(side, at(minutes=2), "idle"),
              da._event("run.info", kind="claude-code", key=f"{side}:i", ts=at(minutes=9), run=side,
                        data={"desktop_id": da.demo_desktop_id(0x43), "parent_desktop_id": da.demo_desktop_id(0x40),
                              "parent_link": "side-session"}, source="claude.desktop-index")]
    found = edges(tree_of(view_of(store_with(tmp_path, events))))
    assert {(parent, fork, "fork"), (parent, again, "resume"), (parent, side, "side_session")} <= found


def test_a_resume_edge_names_the_launched_run_never_the_fork_a_resume_recorded(tmp_path):
    """Draft 2 H3: launch.ended on a second run makes launch_of.setdefault name the launch for it too; the edge still
    connects state.launches[x]["run_id"]."""
    first, second, forked = (da.run_id("claude-code", n) for n in (0x50, 0x51, 0x52))
    a, b = "b6b000a1-0000-4000-8000-0000000000a1", "b6b000a2-0000-4000-8000-0000000000a2"
    events = [da.launched(0x50, at(minutes=50), a), da.started(first, at(minutes=50)), da.status(first, at(minutes=9), "idle"),
              da.launched(0x51, at(minutes=30), b, resumed_from=a), da.started(second, at(minutes=30)),
              da.status(second, at(minutes=8), "idle"),
              da.launch_ended(0x52, at(minutes=7), b), da.started(forked, at(minutes=7)),
              da.status(forked, at(minutes=6), "idle")]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    found = edges(tree)
    assert (first, second, "resume") in found
    assert not any(e[1] == forked for e in found)
    assert nodes(tree)[forked]["fix_round"] is None and nodes(tree)[second]["fix_round"] == 0  # not the launch's run


def test_a_resume_without_a_fork_is_no_self_edge(tmp_path):
    """A resume that keeps its session: both launches name the same run."""
    run = da.run_id("claude-code", 0x53)
    a, b = "b6b000a3-0000-4000-8000-0000000000a3", "b6b000a4-0000-4000-8000-0000000000a4"
    events = [da.launched(0x53, at(minutes=50), a), da.launched(0x53, at(minutes=20), b, resumed_from=a),
              da.started(run, at(minutes=50)), da.status(run, at(minutes=5), "idle")]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert tree["edges"] == [] and tree["cut"]["cycles"] == 0


def test_a_launch_resume_into_a_run_with_a_family_parent_only_orders_and_is_not_served(tmp_path):
    """Draft 2 H3: the tree parent is the family edge; a node never gets a second parent from a launch resume."""
    parent, earlier, run = (da.run_id("claude-code", n) for n in (0x54, 0x55, 0x56))
    a, b = "b6b000a5-0000-4000-8000-0000000000a5", "b6b000a6-0000-4000-8000-0000000000a6"
    events = [da.started(parent, at(minutes=60)), da.status(parent, at(minutes=5), "idle"),
              da.launched(0x55, at(minutes=50), a), da.started(earlier, at(minutes=50)),
              da.status(earlier, at(minutes=4), "idle"),
              da.launched(0x56, at(minutes=20), b, resumed_from=a),
              da.started(run, at(minutes=20), parent=parent, link="resume"), da.status(run, at(minutes=3), "idle")]
    found = edges(tree_of(view_of(store_with(tmp_path, events))))
    assert (parent, run, "resume") in found and (earlier, run, "resume") not in found


def test_an_ended_failed_root_above_a_live_child_is_served_failed(tmp_path):
    root, child = da.run_id("claude-code", 0x57), da.run_id("claude-code", 0x58)
    events = [da.started(root, at(minutes=60)), da.ended(root, at(minutes=20), "fail"),
              da.started(child, at(minutes=30), parent=root, link="subagent"), da.status(child, at(minutes=2), "idle")]
    served = nodes(tree_of(view_of(store_with(tmp_path, events))))
    assert served[root]["status"] == "ended" and served[root]["pill"] == "failed"


# --- pipelines ------------------------------------------------------------------------------------------------------------------
def test_a_pipeline_is_one_group_headed_by_the_implementer_with_its_steps_in_order(demo):
    tree = tree_of(demo)
    # B8b's demo adds a second pipeline (review passed, then the stage-end checks): B6b's is the one with a running step
    assert sorted(p["pipeline_id"] for p in tree["pipelines"]) == sorted([da.B6B_PIPELINE, da.B8B_PIPELINE])
    [pipe] = [p for p in tree["pipelines"] if p["pipeline_id"] == da.B6B_PIPELINE]
    assert pipe["pipeline_id"] == da.B6B_PIPELINE and pipe["root"] == S1
    assert [(s["launch_id"], s["run_id"], s["step"], s["fix_round"], s["verdict"], s["state"]) for s in pipe["steps"]] == [
        (IMPL, S1, "implementer", 0, None, "finished"), (REVIEW, S2, "second-reviewer", 0, "changes", "finished"),
        (FIX, S3, "fix-round", 1, None, "finished"), (REVIEW2, S4, "second-reviewer", 1, None, "running")]
    assert [s["seconds"] for s in pipe["steps"][:3]] == [1200.0, 480.0, 600.0]  # launch.ended's duration_ms
    assert pipe["steps"][3]["seconds"] == 56 * 60.0  # still running: from its launch to now
    served = nodes(tree)
    assert served[S2]["step"] == "second-reviewer" and served[S2]["verdict"] == "changes"  # the agent's claim
    assert served[S3]["fix_round"] == 1 and served[S1]["pipeline_id"] == da.B6B_PIPELINE
    assert served[MAIN]["step"] is None and served[MAIN]["pipeline_id"] is None and served[MAIN]["fix_round"] is None


def test_ended_steps_the_relevant_snapshot_leaves_out_are_derived_as_nodes(demo):
    served = nodes(tree_of(demo))
    assert served[S1]["status"] == "ended" and served[S1]["pill"] == "ended"
    assert served[S4]["status"] == "idle"


def test_an_ended_steps_own_family_is_served_under_it(tmp_path):
    """Review R1: a pipeline step's subagent that ended (so the relevant snapshot leaves it out) is still a node, with
    its family edge to the step, and so is that subagent's own subagent only while it hangs under a served node."""
    impl, sub, review = (da.run_id("claude-code", n) for n in (0x70, 0x71, 0x72))
    pid = "b6b000f7-0000-4000-8000-0000000000f7"
    a, b = "b6b000b1-0000-4000-8000-0000000000b1", "b6b000b2-0000-4000-8000-0000000000b2"
    events = [da.launched(0x70, at(minutes=90), a, pipeline=pid), da.started(impl, at(minutes=90)),
              da.started(sub, at(minutes=85), parent=impl, link="subagent"), da.ended(sub, at(minutes=80), "success"),
              da.ended(impl, at(minutes=70), "success"), da.launch_ended(0x70, at(minutes=70), a),
              da.launched(0x72, at(minutes=60), b, step="second-reviewer", pipeline=pid, parent_launch=a),
              da.started(review, at(minutes=60)), da.status(review, at(minutes=2), "idle")]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert {impl, sub, review} <= set(nodes(tree))
    assert (impl, sub, "subagent") in edges(tree) and (impl, review, "pipeline_next") in edges(tree)
    assert nodes(tree)[sub]["status"] == "ended"



@pytest.mark.parametrize("ended, want", [
    (None, "running"), ({"end_reason": "completed", "outcome": "success"}, "finished"),
    ({"end_reason": "completed", "outcome": "unknown"}, "finished"),
    ({"end_reason": "completed", "outcome": "fail"}, "error"),
    ({"end_reason": "completed", "outcome": "success", "is_error": True}, "error"),
    ({"end_reason": "stopped", "outcome": "cancelled"}, "stopped"), ({"end_reason": "limit"}, "stopped"),
    ({"end_reason": "lost"}, "error"), ({"end_reason": "error"}, "error")])
def test_a_steps_state(ended, want):
    assert api._step_state({"ended": ended}) == want


def test_a_step_whose_run_is_unknown_has_no_run_id_and_a_pruned_implementer_heads_with_the_earliest_kept(tmp_path):
    """Draft 2 L12: the implementer's run gone from the store (only its launch facts left); a step with no transcript."""
    p = "b6b000c0-0000-4000-8000-0000000000c0"
    la, lb, lc = (f"b6b000c{i}-0000-4000-8000-0000000000c{i}" for i in (1, 2, 3))
    rb, rc = da.run_id("claude-code", 0x61), da.run_id("claude-code", 0x62)
    events = [da.launched(0x60, at(minutes=60), la, pipeline=p),  # no transcript: the run is unknown
              da.launched(0x61, at(minutes=40), lb, step="second-reviewer", pipeline=p, parent_launch=la),
              da.started(rb, at(minutes=40)), da.status(rb, at(minutes=5), "idle"),
              da.launched(0x62, at(minutes=20), lc, step="fix-round", pipeline=p, parent_launch=lb, fix_round=1),
              da.started(rc, at(minutes=20)), da.status(rc, at(minutes=4), "idle")]
    [pipe] = tree_of(view_of(store_with(tmp_path, events)))["pipelines"]
    assert [s["run_id"] for s in pipe["steps"]] == [None, rb, rc] and pipe["root"] == rb


def test_pipelines_are_newest_first_and_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "MAX_TREE_PIPELINES", 2)
    monkeypatch.setattr(api, "MAX_PIPELINE_STEPS", 1)
    events = []
    for i in range(3):
        p = f"b6b000d{i}-0000-4000-8000-0000000000d{i}"
        for j in range(2):
            n = 0x70 + i * 2 + j
            events += [da.launched(n, at(minutes=60 - i * 10 - j), f"b6b00{i}{j}d-0000-4000-8000-0000000000{i}{j}",
                                   pipeline=p, step="implementer" if j == 0 else "second-reviewer"),
                       da.started(da.run_id("claude-code", n), at(minutes=60 - i * 10 - j))]
    pipes = tree_of(view_of(store_with(tmp_path, events)))["pipelines"]
    assert [p["pipeline_id"][:8] for p in pipes] == ["b6b000d2", "b6b000d1"]
    assert all(len(p["steps"]) == 1 and p["steps"][0]["step"] == "second-reviewer" for p in pipes)  # the newest step


# --- orphans and cycles ---------------------------------------------------------------------------------------------------------
def test_a_child_whose_parent_is_not_kept_is_a_root(tmp_path):
    gone, child = da.run_id("claude-code", 0x80), da.run_id("claude-code", 0x81)
    events = [da.started(child, at(minutes=10), parent=gone, link="subagent"), da.status(child, at(minutes=2), "idle")]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert gone not in nodes(tree) and nodes(tree)[child]["link"] == "subagent"  # the UI: "parent not kept"
    assert not any(e["to"] == child for e in tree["edges"])


def test_a_planted_launch_cycle_is_broken_at_the_newest_edge_and_counted(tmp_path):
    a, b, c = (f"b6b000e{i}-0000-4000-8000-0000000000e{i}" for i in (1, 2, 3))
    ra, rb, rc = (da.run_id("claude-code", n) for n in (0x90, 0x91, 0x92))
    p = "b6b000e0-0000-4000-8000-0000000000e0"
    events = [da.launched(0x90, at(minutes=50), a, pipeline=p, parent_launch=b),
              da.launched(0x91, at(minutes=40), b, step="second-reviewer", pipeline=p, parent_launch=a),
              da.launched(0x92, at(minutes=30), c, step="fix-round", pipeline=p, parent_launch=c, resumed_from=a)]
    events += [e for r in (ra, rb, rc) for e in (da.started(r, at(minutes=45)), da.status(r, at(minutes=3), "idle"))]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    found = edges(tree)
    assert (rb, ra, "pipeline_next") in found  # the older launch's edge is kept...
    assert (ra, rb, "pipeline_next") not in found  # ...and the one that closes the loop (into the newer launch) is cut
    assert (ra, rc, "resume") in found and (rc, rc, "pipeline_next") not in found  # a self-loop is a cycle too
    assert tree["cut"]["cycles"] == 2


def test_launch_edges_check_a_long_chain_without_counting_a_diamond():
    """A fix round has two sources (the review it follows and the implementer it resumes): a diamond, not a cycle."""
    state = api._State()
    ids = [f"b6b000f{i}-0000-4000-8000-0000000000f{i}" for i in range(4)]
    for i, (launch, parent, resumed) in enumerate(((ids[0], None, None), (ids[1], ids[0], None),
                                                   (ids[2], ids[1], ids[0]), (ids[3], ids[2], None))):
        state.launches[launch] = {"launch_id": launch, "run_id": None, "launched_at": f"2026-11-20T10:0{i}:00.000Z",
                                  "data": {"parent_launch": parent, "resumed_from_launch": resumed}}
    found, cycles = api._launch_edges(state)
    assert cycles == 0 and len(found) == 4
    state.launches[ids[0]]["data"]["parent_launch"] = ids[3]  # the oldest now follows the newest: a loop of four
    found, cycles = api._launch_edges(state)
    assert cycles == 1 and (ids[2], ids[3], "pipeline_next") not in found and (ids[3], ids[0], "pipeline_next") in found


def test_a_family_loop_across_the_snapshot_and_the_extra_rows_is_cut_and_counted(tmp_path):
    """Each set alone is cycle-free; a forged pair of links through an ended launch run is not."""
    live, gone = da.run_id("claude-code", 0xA0), da.run_id("claude-code", 0xA1)
    lid = "b6b000a9-0000-4000-8000-0000000000a9"
    events = [da.started(live, at(minutes=30), parent=gone, link="subagent"), da.status(live, at(minutes=2), "idle"),
              da.launched(0xA1, at(minutes=40), lid), da.started(gone, at(minutes=40), parent=live, link="subagent"),
              da.ended(gone, at(minutes=35), "success", parent=live)]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert tree["cut"]["cycles"] == 1 and len([e for e in tree["edges"] if e["kind"] == "subagent"]) == 1
    assert {live, gone} <= set(nodes(tree))


# --- bounds ---------------------------------------------------------------------------------------------------------------------
def _units(tree) -> list[set]:
    """The tree's families, a pipeline's steps joined (every edge kind joins)."""
    up = {n["run_id"]: n["run_id"] for n in tree["nodes"]}

    def find(r):
        while up[r] != r:
            r = up[r]
        return r

    for e in tree["edges"]:
        up[find(e["to"])] = find(e["from"])
    units: dict = {}
    for r in up:
        units.setdefault(find(r), set()).add(r)
    return list(units.values())


def test_the_node_cap_keeps_the_boards_families_first_whole_and_counts_the_rest(demo, monkeypatch):
    full = tree_of(demo)
    monkeypatch.setattr(api, "MAX_TREE_NODES", 6)
    tree = tree_of(demo)
    served = nodes(tree)
    assert 0 < len(served) <= 6 and tree["cut"]["left_out"] == len(full["nodes"]) - len(served)
    # second review L1: a family is served whole or not at all (a smaller one further on fills the room)
    for unit in _units(full):
        assert unit <= set(served) or not unit & set(served), sorted(unit)
    assert set(served) <= {n["run_id"] for n in full["nodes"]}
    on_board = {r["run_id"] for g in api.live(demo, "off", now=NOW)["groups"] for r in g["runs"]}
    older = {r["run_id"] for r in api.live(demo, "off", now=NOW)["older"]}
    assert not older & set(served)  # Older (tier 2) is cut before any family on the board (tier 0)
    assert on_board & set(served)
    pipeline = nodes(full)[S4]  # the pipeline has a step on the board (idle): its family is placed with the board's
    assert pipeline["status"] == "idle" and S4 in on_board
    for e in tree["edges"]:  # a cut never orphans a kept node: parents come first
        assert e["from"] in served and e["to"] in served
    kept = [n["run_id"] for n in tree["nodes"]]
    for e in tree["edges"]:
        if e["kind"] == "subagent":
            assert kept.index(e["from"]) < kept.index(e["to"])


def test_under_the_cap_a_board_family_wins_over_a_newer_finished_pipeline(tmp_path, monkeypatch):
    """The board first, whatever its age: a run idle for 30 minutes beats a pipeline that ended a minute ago."""
    monkeypatch.setattr(api, "MAX_TREE_NODES", 1)
    board = da.run_id("claude-code", 0x59)
    lid, p = "b6b000a7-0000-4000-8000-0000000000a7", "b6b000a8-0000-4000-8000-0000000000a8"
    step = da.run_id("claude-code", 0x5A)
    events = [da.started(board, at(minutes=60)), da.status(board, at(minutes=30), "idle"),
              da.launched(0x5A, at(minutes=10), lid, pipeline=p), da.started(step, at(minutes=10)),
              da.ended(step, at(minutes=1), "success"), da.launch_ended(0x5A, at(minutes=1), lid)]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert [n["run_id"] for n in tree["nodes"]] == [board] and tree["cut"]["left_out"] == 1


def test_the_node_cap_is_500_and_there_is_no_depth_cap():
    assert api.MAX_TREE_NODES == 500  # Draft 2 L13: no depth cap of 8 (MAX_FAMILY_DEPTH and MAX_INHERIT bound depth)


def test_a_family_deeper_than_eight_is_served_whole(tmp_path):
    chain = [da.run_id("claude-code", 0xB0 + i) for i in range(12)]
    events = []
    for i, run in enumerate(chain):
        events += [da.started(run, at(minutes=60 - i), parent=chain[i - 1] if i else None, link="subagent" if i else None),
                   da.status(run, at(minutes=2), "idle")]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert len(tree["edges"]) == 11 and tree["cut"]["left_out"] == 0


# --- privacy ----------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("level", ["semi", "full"])
def test_no_name_or_title_is_served_at_semi_or_full(demo, level):
    text = json.dumps(tree_of(demo, level))
    for secret in da.DEMO_PRIVATE:
        assert secret not in text
    assert all(n["project"] is None and n["title"] is None and n["project_hash"] is None for n in tree_of(demo, level)["nodes"])


def test_at_full_nothing_new_is_served(demo):
    tree = tree_of(demo, "full")
    assert all(n["model"] is None and n["desktop_id"] is None and n["agent_type"] is None for n in tree["nodes"])
    text = json.dumps(tree)
    for word in ("brief_path", "report_path", "repo", "docs/briefs", "h:7a6b5c4d3e2f1a0b", "base_commit"):
        assert word not in text
    for step in tree["pipelines"][0]["steps"]:
        assert set(step) == {"launch_id", "run_id", "step", "fix_round", "verdict", "state", "launched_at", "ended_at",
                             "seconds", "checks_passed"}  # B8b: a checks step's verdict (a bool, null elsewhere)


def test_names_show_at_off_as_on_the_board(demo):
    served = nodes(tree_of(demo, "off"))
    assert served[S1]["project"] == da.DEMO_PROJECTS[0]  # a launched run: named by its launch's project (display fix)
    assert served[ROOT]["project"] == da.DEMO_PROJECTS[2]


def test_an_unknown_privacy_level_is_served_as_full(demo):
    assert tree_of(demo, "bogus") == tree_of(demo, "full")


# --- no cache (Draft 2 H2) ----------------------------------------------------------------------------------------------------
def test_the_tree_is_built_per_call_from_the_clock_and_the_settings(tmp_path):
    path = store_with(tmp_path, da.all_demo_events(NOW))
    holder = {"settings": da.demo_settings()}
    view = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=lambda: holder["settings"])
    first = nodes(api.live(view, "off", now=NOW)["tree"])
    later = nodes(api.live(view, "off", now=NOW + timedelta(seconds=30))["tree"])
    assert later[S4]["seconds_in_status"] == first[S4]["seconds_in_status"] + 30  # the clock moved, seq did not
    from core.agents.agents_settings import AgentsSettings
    holder["settings"] = AgentsSettings({}, True, "file", frozenset())
    view.refresh(force=True)  # (the view reads its settings once per refresh; seq has not moved)
    renamed = nodes(api.live(view, "off", now=NOW)["tree"])
    assert renamed[ROOT]["project"] != first[ROOT]["project"]


def test_a_link_that_arrives_adds_its_edge_on_the_next_answer(tmp_path):
    path = store_with(tmp_path, da.all_demo_events(NOW))
    view = view_of(path)
    late = da.run_id("claude-code", 0xC0)
    assert not any(e["to"] == late for e in tree_of(view)["edges"])
    with Store(path, Salt.fixed()) as store:
        store.append([da.started(late, at(minutes=1), parent=MAIN, link="subagent"), da.status(late, at(seconds=30), "idle")])
    view.refresh(force=True)
    assert (MAIN, late, "subagent") in edges(tree_of(view))


def test_an_absent_store_has_an_empty_tree(tmp_path):
    view = view_of(tmp_path / "missing.sqlite3")
    assert tree_of(view) == {"nodes": [], "edges": [], "pipelines": [], "cut": {"left_out": 0, "cycles": 0}}


# --- the ended root with a live child (Running now) -----------------------------------------------------------------------------
def test_an_ended_root_is_a_node_above_its_live_child(demo):
    live = api.live(demo, "off", now=NOW)
    served = nodes(live["tree"])
    assert served[ROOT]["status"] == "ended" and ROOT not in {r["run_id"] for g in live["groups"] for r in g["runs"]}
    assert FSUB in {r["run_id"] for g in live["groups"] for r in g["runs"]}  # the board lists the child at its top


def test_the_demo_keeps_the_other_specs_counts(demo):
    assert len(api.attention(demo, "off", now=NOW)["items"]) == 3
    assert api.live(demo, "off", now=NOW)["counts"]["older_idle"] == 2
    assert OLD_IDLE in nodes(tree_of(demo)) and nodes(tree_of(demo))[OLD_IDLE]["stale"] is True


# --- the S4-perf bound on a large synthetic store -------------------------------------------------------------------------------
@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
@pytest.mark.machine_dependent("a speed or load bound set for this PC; the spare PC is slower or busier")
def test_a_large_store_answers_within_the_budget(tmp_path):
    """3000 live runs in families of four, 450 launches in 150 pipelines: the live answer with its tree stays well under
    the S4-perf fetch bound (300 ms) on a warm view; the tree is cut at 500 nodes."""
    events = []
    for f in range(750):
        top = da.run_id("claude-code", 0x10000 + f * 4)
        events += [da.started(top, at(minutes=90)), da.status(top, at(minutes=5), "idle")]
        parent = top
        for k in range(1, 4):
            child = da.run_id("claude-code", 0x10000 + f * 4 + k)
            events += [da.started(child, at(minutes=80), parent=parent, link="subagent"),
                       da.status(child, at(minutes=4), "idle")]
            parent = child
    for p in range(150):
        pid = f"{p:08x}-b6b0-4000-8000-000000000000"
        prev = None
        for s, step in enumerate(("implementer", "second-reviewer", "fix-round")):
            n = 0x40000 + p * 3 + s
            launch = f"{n:08x}-b6b1-4000-8000-000000000000"
            run = da.run_id("claude-code", n)
            events += [da.launched(n, at(minutes=200 - s), launch, step=step, pipeline=pid, parent_launch=prev),
                       da.started(run, at(minutes=200 - s)), da.ended(run, at(minutes=150 - s), "success"),
                       da.launch_ended(n, at(minutes=150 - s), launch)]
            prev = launch
    view = api.AgentsView(store_with(tmp_path, events), clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=da.demo_settings, max_events=10 ** 7)
    # TS: read the whole store first, and wait for the view to say so. Each refresh reads for at most its own slice, and
    # an unforced one within REFRESH_MIN_S of the last reads nothing, so a fixed count of answers could stop while still
    # behind (seen about 1 run in 30: the timed answers were then partial). Forced refreshes, bounded by time, not count.
    give_up = time.monotonic() + 20.0  # (under pytest.ini's 30 s test timeout, so this message is the one seen)
    while (status := view.refresh(force=True))["partial"]:
        assert time.monotonic() < give_up, "the view never caught up with the store"
    assert status["present"] and view.warmup() == "ready"  # caught up before timing: the answers below are warm and whole
    best = float("inf")
    gc.collect()  # TS fix round: no collection of the build's garbage inside a timed read
    gc.disable()
    try:
        for _ in range(10):  # the best of 10 warm reads (a loaded machine, -n 8, can stall several)
            start = time.perf_counter()
            answer = api.live(view, "off", now=NOW)
            best = min(best, time.perf_counter() - start)
    finally:
        gc.enable()
    assert answer["partial"] is False
    cut = answer["tree"]["cut"]
    # the newest MAX_TREE_PIPELINES (100) pipelines are served, 300 steps: the other 50 are no nodes at all
    assert (len(answer["tree"]["nodes"]), cut["left_out"]) == (500, 3000 + 300 - 500), cut
    assert best < 0.3 * _tracing_factor(), best


def _tracing_factor() -> float:
    """The S4-perf bound is for an untraced process; the mutation tool's baseline runs under coverage tracing, which
    slows this pure-Python path several times over (as test_agents_api_view notes), so there the bound is 5x."""
    try:
        import coverage
    except ImportError:  # pragma: no cover
        return 1.0
    return 5.0 if coverage.Coverage.current() is not None or sys.gettrace() is not None else 1.0


# --- second review fix round ----------------------------------------------------------------------------------------------------
def test_ended_plain_launches_are_no_nodes(tmp_path):
    """M1: a launch outside any pipeline whose run ended is never drawn, so it is not served (nor derived): only the
    served pipelines' steps join the board and Older."""
    events = []
    plain = []
    for k in range(40):
        n = 0x90 + k
        lid = f"b6b0{n:04x}-0000-4000-8000-00000000{n:04x}"
        run = da.run_id("claude-code", n)
        plain.append(run)
        events += [da.launched(n, at(minutes=120 - k), lid), da.started(run, at(minutes=120 - k)),
                   da.ended(run, at(minutes=100 - k), "success"), da.launch_ended(n, at(minutes=100 - k), lid)]
    step = da.run_id("claude-code", 0xF0)
    sid, pid = "b6b000f0-0000-4000-8000-0000000000f0", "b6b000f1-0000-4000-8000-0000000000f1"
    events += [da.launched(0xF0, at(minutes=50), sid, pipeline=pid), da.started(step, at(minutes=50)),
               da.ended(step, at(minutes=40), "success"), da.launch_ended(0xF0, at(minutes=40), sid)]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert not set(plain) & set(nodes(tree))
    assert step in nodes(tree) and tree["cut"]["left_out"] == 0


def test_an_older_runs_ended_ancestor_is_no_node(tmp_path):
    """L2: the client nests an Older run only under another Older run, so its ended parent is not served (and not
    counted as left out)."""
    parent, child = da.run_id("claude-code", 0xE0), da.run_id("claude-code", 0xE1)
    events = [da.started(parent, at(hours=9)), da.ended(parent, at(hours=8), "success"),
              da.started(child, at(hours=9), parent=parent, link="subagent"), da.status(child, at(hours=7), "idle")]
    view = view_of(store_with(tmp_path, events))
    answer = api.live(view, "off", now=NOW)
    assert [r["run_id"] for r in answer["older"]] == [child]
    assert set(nodes(answer["tree"])) == {child} and answer["tree"]["cut"]["left_out"] == 0


def test_an_ended_steps_ancestor_by_parent_desktop_id_is_served(tmp_path):
    """L3: the ancestor walk for derived rows resolves a parent desktop id, as the families do: an ended step whose
    run.info names its parent only by desktop id hangs under that (ended) parent."""
    parent, step = da.run_id("claude-code", 0xD0), da.run_id("claude-code", 0xD1)
    sid, pid = "b6b000d1-0000-4000-8000-0000000000d1", "b6b000d2-0000-4000-8000-0000000000d2"
    events = [da.started(parent, at(minutes=90)), da.info(parent, at(minutes=90), da.demo_desktop_id(0xD0)),
              da.ended(parent, at(minutes=60), "success"),
              da.launched(0xD1, at(minutes=80), sid, pipeline=pid), da.started(step, at(minutes=80)),
              da._event("run.info", kind="claude-code", key=f"{step}:i", ts=at(minutes=80), run=step,
                        data={"desktop_id": da.demo_desktop_id(0xD1), "parent_desktop_id": da.demo_desktop_id(0xD0),
                              "parent_link": "side-session"}, source="claude.desktop-index"),
              da.ended(step, at(minutes=70), "success"), da.launch_ended(0xD1, at(minutes=70), sid)]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert {parent, step} <= set(nodes(tree))
    assert (parent, step, "side_session") in edges(tree)


def test_a_family_too_big_for_the_room_left_is_skipped_for_a_smaller_one(tmp_path, monkeypatch):
    """L1: with room for 3, a board family of 2 is kept, the next (newer-ranked) family of 3 is skipped whole, and a
    family of 1 after it still fits."""
    monkeypatch.setattr(api, "MAX_TREE_NODES", 3)
    a, a1 = da.run_id("claude-code", 0xC0), da.run_id("claude-code", 0xC1)
    b, b1, b2 = (da.run_id("claude-code", n) for n in (0xC2, 0xC3, 0xC4))
    c = da.run_id("claude-code", 0xC5)
    events = [da.started(a, at(minutes=30)), da.status(a, at(minutes=1), "idle"),
              da.started(a1, at(minutes=29), parent=a, link="subagent"), da.status(a1, at(minutes=1), "idle"),
              da.started(b, at(minutes=30)), da.status(b, at(minutes=2), "idle"),
              da.started(b1, at(minutes=29), parent=b, link="subagent"), da.status(b1, at(minutes=2), "idle"),
              da.started(b2, at(minutes=28), parent=b, link="subagent"), da.status(b2, at(minutes=2), "idle"),
              da.started(c, at(minutes=30)), da.status(c, at(minutes=3), "idle")]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    assert set(nodes(tree)) == {a, a1, c} and tree["cut"]["left_out"] == 3


def test_edge_ids_are_checked_like_node_ids(tmp_path):
    """Nit: an edge names the same id its nodes are served under."""
    tree = tree_of(view_of(store_with(tmp_path, da.all_demo_events(NOW))))
    served = set(nodes(tree))
    assert all(e["from"] in served and e["to"] in served for e in tree["edges"])


def test_a_first_family_bigger_than_the_cap_is_cut_parents_first(tmp_path, monkeypatch):
    """L1: the first family is always kept; when it alone is over the cap it is cut, parents before children."""
    monkeypatch.setattr(api, "MAX_TREE_NODES", 3)
    top = da.run_id("claude-code", 0xB0)
    kids = [da.run_id("claude-code", 0xB1 + k) for k in range(4)]
    events = [da.started(top, at(minutes=30)), da.status(top, at(minutes=1), "idle")]
    for k, kid in enumerate(kids):
        events += [da.started(kid, at(minutes=29 - k), parent=top, link="subagent"), da.status(kid, at(minutes=1), "idle")]
    tree = tree_of(view_of(store_with(tmp_path, events)))
    served = [n["run_id"] for n in tree["nodes"]]
    assert len(served) == 3 and served[0] == top and tree["cut"]["left_out"] == 2
    assert all(e["from"] == top for e in tree["edges"])
