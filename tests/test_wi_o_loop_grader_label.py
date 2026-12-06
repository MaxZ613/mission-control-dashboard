"""wi-o: a loop's grader rows (its `claude -p` calls, filed under the loop with link "loop") are named by the loop's own
project, on the Agents page and in the /ingest/status list, by one rule (projections.named_project); a user rename of
the grader's own eval folder still wins (docs/briefs/wi-o-loop-grader-label.md). The mixed temp store is wi-n's
(tests/wi_n_fixtures.py) with wi-o's runs (wio=True): a second loop with a project, three graders (a registry-filed
one, a C9 claim-filed one, a renamed one), a grader's subagent, and a link-"loop" run under a script run that is no loop.
"""

import dataclasses

import pytest
import test_wi_n_status_matches_page as wn
import wi_n_fixtures as fx

from core.agents import agents_settings, api
from core.agents import projections as pj
from core.agents import status_route as sr

R = fx.RUNS
GRADERS = ("grader", "grader_claim")  # named by the loop
LABEL_FIELDS = ("project", "project_masked", "project_hash")
LEVELS = ("off", "semi", "full")


@pytest.fixture
def store(tmp_path):
    from core.agents.salt import Salt
    from core.agents.store import Store
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def with_labels(**labels):
    base = fx.settings()
    return dataclasses.replace(base, labels={**base.labels, **labels})


def page_runs(live) -> dict:
    """run id -> the served run (Running now's rows and the tree's nodes: every place the page names a run)."""
    out = {}

    def walk(nodes):
        for n in nodes:
            out[n["run_id"]] = n
            walk(n.get("children", []))

    for g in live["groups"]:
        walk(g["runs"])
    for node in live["tree"]["nodes"]:
        out.setdefault(node["run_id"], node)
    return out


def names(run) -> tuple:
    return tuple(run[k] for k in LABEL_FIELDS)


def list_labels(made) -> dict:
    return {run_id: row["label"] for run_id, row in sr.ranked_rows(wn.parts_of(made), [])}


# --- the label, on both sides -----------------------------------------------------------------------------------------------
def test_a_grader_under_a_loop_shows_the_loop_s_label_on_the_page_and_in_the_list(store):
    made = wn.build(store, wio=True)
    live, _attention = wn.page(store, level="off")
    runs = page_runs(live)
    loop = runs[R["loop2"]]
    assert names(loop) == ("#bbbbbb", False, fx.BETA)  # the loop row: its repo's project
    labels = list_labels(made)
    assert labels[R["loop2"]] == "#bbbbbb"
    for key in GRADERS:  # the registry-filed grader and the one filed only by a C9 loop claim alike
        assert names(runs[R[key]]) == names(loop), key
        assert labels[R[key]] == labels[R["loop2"]], key
        assert runs[R[key]]["link"] == "loop"
    # before wi-o they were named by their own eval folders' hashes
    assert "#dddddd" not in {runs[R[k]]["project"] for k in GRADERS} | {labels[R[k]] for k in GRADERS}


def test_a_renamed_loop_project_names_its_graders_too(store):
    settings = with_labels(**{fx.BETA: "Calendar"})
    made = wn.build(store, settings, wio=True)
    runs = page_runs(wn.page(store, settings, level="off")[0])
    labels = list_labels(made)
    for key in ("loop2", *GRADERS):
        assert names(runs[R[key]]) == ("Calendar", False, fx.BETA), key
        assert labels[R[key]] == "Calendar", key


def test_a_user_rename_of_the_grader_s_own_project_still_wins(store):
    made = wn.build(store, with_labels(**{fx.BETA: "Calendar"}), wio=True)
    live, _attention = wn.page(store, with_labels(**{fx.BETA: "Calendar"}), level="off")
    runs = page_runs(live)
    assert names(runs[R["grader_renamed"]]) == ("Graders", False, fx.EVAL3)  # its own name and its own hash (renamable)
    assert list_labels(made)[R["grader_renamed"]] == "Graders"


def test_a_rename_cleared_hands_the_grader_back_to_the_loop(store):
    base = fx.settings()
    settings = dataclasses.replace(base, labels={k: v for k, v in base.labels.items() if k != fx.EVAL3})
    made = wn.build(store, settings, wio=True)
    runs = page_runs(wn.page(store, settings, level="off")[0])
    assert names(runs[R["grader_renamed"]]) == names(runs[R["loop2"]])
    assert list_labels(made)[R["grader_renamed"]] == "#bbbbbb"


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("loop_label", [None, "Calendar"])
def test_privacy_the_grader_row_s_label_equals_the_loop_row_s_on_both_sides(store, level, loop_label):
    """At off, semi and full the grader shows exactly what the loop row shows: never the repo name where the loop row
    hides it, and nothing beyond the loop row's own text at off. The list (no privacy level: wi-l) matches too."""
    settings = with_labels(**{fx.BETA: loop_label}) if loop_label else fx.settings()
    made = wn.build(store, settings, wio=True)
    live, attention = wn.page(store, settings, level=level)
    runs = page_runs(live)
    loop = names(runs[R["loop2"]])
    for key in GRADERS:
        assert names(runs[R[key]]) == loop, (key, level)
    if level != "off":
        assert loop == (None, True, None)  # masked: no name, no hash
        text = repr(live) + repr(attention)
        assert "Calendar" not in text and "#bbbbbb" not in text and fx.BETA not in text
    labels = list_labels(made)
    assert {labels[R[k]] for k in GRADERS} == {labels[R["loop2"]]} == {loop_label or "#bbbbbb"}


def test_the_run_detail_and_its_children_name_the_grader_by_the_loop(store):
    wn.build(store, wio=True)
    view = wn.view_of(store)
    detail = api.run_detail(view, R["loop2"], "off", fx.NOW)
    children = {c["run_id"]: c for c in detail["children"]}
    for key in ("grader", "grader_renamed"):  # (the claim-filed one is a child on the board; its detail below)
        assert R[key] in children, key
    assert names(children[R["grader"]]) == names(detail["run"])
    assert names(children[R["grader_renamed"]])[0] == "Graders"
    own = api.run_detail(view, R["grader_claim"], "off", fx.NOW)["run"]
    assert names(own) == names(detail["run"]) and own["link"] == "loop"


def test_without_a_row_the_tracker_s_first_edge_names_the_grader(store):
    """An alert names its run without a row (alert_view): the tracker's first family edge gives the same name."""
    wn.build(store, wio=True)
    view = wn.view_of(store)
    view.refresh()
    with view._lock:
        state = view.state()
        for key in GRADERS:
            assert api._names(view, state, R[key], "off")["project"] == "#bbbbbb", key
        assert api._names(view, state, R["loop_not_loop"], "off")["project"] == "#111111"


# --- other runs unchanged ---------------------------------------------------------------------------------------------------
def test_non_loop_runs_keep_their_own_names(store):
    """A link-"loop" run under a script run that is no loop, a non-loop subagent and the first loop's own sessions are
    named as before. (5.2 D8x: a grader's own subagent now takes the loop's name too: tests/test_d8x_grader_fold.py.)"""
    made = wn.build(store, wio=True)
    runs = page_runs(wn.page(store, level="off")[0])
    labels = list_labels(made)
    assert names(runs[R["loop_not_loop"]]) == ("#111111", False, fx.EVAL4) and runs[R["loop_not_loop"]]["link"] == "loop"
    assert labels[R["loop_not_loop"]] == "#111111"
    assert names(runs[R["grader_sub"]]) == names(runs[R["loop2"]])  # 5.2 D8x (was its grader's own "#dddddd")
    assert labels[R["grader_sub"]] == "#bbbbbb (Explore)"
    assert names(runs[R["side_sub1"]]) == ("Atlas", False, fx.ATLAS) and labels[R["side_sub1"]] == "Atlas (Explore)"
    for key in ("loop_s1", "loop_s2"):  # the first loop has no project: its sessions none either, under it as before
        assert names(runs[R[key]]) == (None, False, None)
        assert labels[R[key]] == sr.NO_PROJECT
        assert runs[R[key]] in runs[R["loop"]]["children"]
    assert {runs[R[k]]["run_id"] for k in GRADERS} <= {c["run_id"] for c in runs[R["loop2"]]["children"]}


def test_a_loop_s_sessions_take_its_name_with_or_without_a_project(store):
    """The first loop's sessions (no project of their own) take its project when it has one: the rule is the loop's."""
    events = fx.launch_events(True)
    for e in events:
        if e["run_id"] == R["loop"] and e["type"] == "run.started":
            e["data"]["project_label"] = fx.GAMMA
    made = wn.collector.Collector(store, {}, settings=fx.settings())
    made._store_batch(wn.hook_ingest._Batch(fx.adapter_events(True, True)))
    wn.collector.store_launch_events(made, events)
    runs = page_runs(wn.page(store, level="off")[0])
    labels = list_labels(made)
    for key in ("loop_s1", "loop_s2"):
        assert names(runs[R[key]]) == ("#cccccc", False, fx.GAMMA) and labels[R[key]] == "#cccccc", key


# --- the page is otherwise unchanged ----------------------------------------------------------------------------------------
def _diffs(a, b, path=()):
    """The paths where two answers differ (dict keys, list indexes), with the run id of the nearest enclosing run."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append((path + (k,), a.get("run_id")))
            else:
                for p, owner in _diffs(a[k], b[k], path + (k,)):
                    out.append((p, owner or a.get("run_id")))
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in _diffs(x, y, path + (i,))]
    return [] if a == b else [(path, None)]


@pytest.mark.parametrize("titles", [False, True])
@pytest.mark.parametrize("level", LEVELS)
def test_the_page_changes_only_in_the_graders_label_fields(store, level, titles, monkeypatch):
    """The wi-n hash pins are kept (taken without these runs). With them, the page's answers differ from the rule's base
    (each run named by its own project, as at 835e808) only in the graders' project / project_masked / project_hash;
    with the titles opt-in on too (review 11: a title is never inherited, the loop's "loop calendar" stays its own)."""
    settings = dataclasses.replace(with_labels(**{fx.BETA: "Calendar"}), titles=titles)
    wn.build(store, settings, wio=True)
    now = wn.page(store, settings, level=level)
    monkeypatch.setattr(pj, "named_project", lambda run_id, link, parent, project_of, is_loop, renamed, path=():
                        project_of(run_id))
    before = wn.page(store, settings, level=level)
    found = _diffs(list(now), list(before))
    graders = {R[k] for k in (*GRADERS, "grader_sub")}  # (5.2 D8x: the grader's subagent takes the loop's name too)
    for path, owner in found:
        assert owner in graders and path[-1] in LABEL_FIELDS, (path, owner)
    if level == "off":  # unmasked: the text and its hash change, in every place the page names a grader
        assert {p[-1] for p, _o in found} == {"project", "project_hash"}
        assert {o for _p, o in found} == graders
    else:  # masked both ways (semi, full): the page is byte for byte the base's
        assert found == []


def test_the_wi_n_pins_still_hold_without_wi_o_s_runs():
    """The settings' new label (a hash no wi-n run has) is the only fixture change wi-n's pins see."""
    assert set(fx.WIO_LABELS) == {fx.EVAL3}
    assert not any(e["data"].get("project_label") == fx.EVAL3 for e in fx.everything())


# --- one rule ---------------------------------------------------------------------------------------------------------------
def test_both_sides_judge_a_loop_run_alike(store):
    made = wn.build(store, wio=True)
    view = wn.view_of(store)
    view.refresh()
    get, _done = sr._metas(made, made.tracker.snapshot(fx.NOW, relevant_only=True), fx.NOW.timestamp())
    with view._lock:
        state = view.state()
        for key, run_id in R.items():
            if get(run_id) is not None:
                assert api._loop_run(state, run_id) == sr.loop_run(get(run_id)), key
        assert {k for k, r in R.items() if api._loop_run(state, r)} == {"loop", "loop2"}


@pytest.mark.parametrize("link, parent, renamed, want", [
    ("loop", "L", False, "loop's"),
    ("loop", "L", True, "own"),  # the user's rename wins
    ("subagent", "L", False, "own"),
    (None, "L", False, "own"),
    ("loop", None, False, "own"),
    ("loop", "R", False, "own"),  # its own parent: never itself
    ("loop", "N", False, "own"),  # a parent that is no loop
    ("loop", "E", False, None),  # a loop with no project: no project, as the loop row (review 5: the brief's rule)
])
def test_named_project_rule(link, parent, renamed, want):
    project = {"R": "own", "L": "loop's", "N": "other", "E": None}
    got = pj.named_project("R", link, parent, project.get, lambda r: r in ("L", "E"),
                           lambda label: renamed and label == "own")
    assert got == want


def test_user_renamed_needs_a_clean_label_for_a_salted_hash():
    s = agents_settings.AgentsSettings({fx.EVAL3: "Graders"}, False, "file")
    assert pj.user_renamed(fx.EVAL3, s)
    assert not pj.user_renamed(fx.EVAL1, s) and not pj.user_renamed(None, s) and not pj.user_renamed("l:Graders", s)
    assert not pj.user_renamed(fx.EVAL3, None)
    planted = dataclasses.replace(s, labels={fx.EVAL3: "bad\nlabel"})
    assert not pj.user_renamed(fx.EVAL3, planted)


def test_a_forged_loop_start_makes_no_loop_on_either_side(store):
    """Review 8: only the loop wiring's own loop.started (the launcher's envelope) marks a loop run. A client script's
    (/ingest/report's envelope) with a link-"loop" child under it names nothing on either side."""
    fake, child = fx.sc(9), fx.cc(29)
    client = {"source": "script.client", "auth": "ingest-token"}
    events = fx.launch_events(True) + [
        fx.script(fake, "run.started", fx.at(3600), {"session_id": "11111111-0000-4000-8000-000000000009",
                                                     "project_label": fx.ATLAS}, **client),
        fx.script(fake, "loop.started", fx.at(3600), {"version": 1, "iterations": 3, "best_of": 1, "cost_cap_usd": 5.0},
                  native=f"loop:{fake}:started", **client),
        fx.script(fake, "run.status", fx.at(3600), {"status": "working"}, **client)]
    made = wn.collector.Collector(store, {}, settings=fx.settings())
    made._store_batch(wn.hook_ingest._Batch(fx.adapter_events(True, True) + [
        fx.da.started(child, fx.at(600), project=fx.EVAL4, parent=fake, link="loop"),
        fx.da.status(child, fx.at(500), "working"), fx.da.usage(child, fx.at(24), 1)]))
    wn.collector.store_launch_events(made, events)
    runs = page_runs(wn.page(store, level="off")[0])
    assert names(runs[child]) == ("#111111", False, fx.EVAL4)
    assert list_labels(made)[child] == "#111111"
    assert names(runs[R["grader"]])[0] == "#bbbbbb"  # (the real loop's graders still take its name)
