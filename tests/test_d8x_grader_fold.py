"""5.2 D8x (R-O-3): a loop grader session's own subagents fold into their loop (docs/briefs/s5-2-d8x-grader-fold.md).

wi-o names a loop's `claude -p` sessions (link "loop" under a loop run) by the loop's project. Their subagents (link
"subagent" under such a session, at any depth) kept their own (the eval folder's hash), so they showed as a project of
their own. Now they are named as their session is (projections.grader_path + named_project), on the Agents page and in
the /ingest/status list (`agents_status.py --list --json`) alike. The mixed temp store is wi-n's with wi-o's runs
(tests/wi_n_fixtures.py, wio=True), plus deeper subagents and a subagent under a link-"loop" run whose parent is no loop.
"""

import json
import time

import pytest
import test_wi_n_status_matches_page as wn
import test_wi_o_loop_grader_label as wo
import wi_n_fixtures as fx

from core.agents import api
from core.agents import projections as pj
from core.agents import status_route as sr
from tools import agents_status as tool
from tools import demo_agents as da

R = fx.RUNS
LEVELS = ("off", "semi", "full")
# the grader's subagent (wi-o's grader_sub, no project of its own) has a subagent with its own eval-folder project, and
# that one a subagent too (depth 3 under the grader)
SUB2, SUB3 = fx.cc(25, "agent-g2"), fx.cc(25, "agent-g3")
NL_SUB = fx.cc(28, "agent-n1")  # a subagent of the link-"loop" run whose parent is a script that is no loop
RENAMED_SUB = fx.cc(27, "agent-r1")  # a subagent of the grader whose eval folder the user renamed ("Graders")
EVAL5 = "h:5555555555555555"
SUB_LABEL = {EVAL5: "Deep"}


def deep_events() -> list[dict]:
    """Deeper subagents, all working recently (on the board)."""
    sub = R["grader_sub"]
    return [da.started(SUB2, fx.at(280), project=fx.EVAL1, parent=sub, link="subagent", extra={"agent_type": "Explore"}),
            da.usage(SUB2, fx.at(16), 1, parent=sub),
            da.started(SUB3, fx.at(260), project=EVAL5, parent=SUB2, link="subagent"),
            da.usage(SUB3, fx.at(14), 1, parent=SUB2),
            da.started(NL_SUB, fx.at(280), project=fx.EVAL4, parent=R["loop_not_loop"], link="subagent"),
            da.usage(NL_SUB, fx.at(15), 1, parent=R["loop_not_loop"]),
            da.started(RENAMED_SUB, fx.at(280), project=fx.EVAL1, parent=R["grader_renamed"], link="subagent"),
            da.usage(RENAMED_SUB, fx.at(15), 1, parent=R["grader_renamed"])]


SUBS = (R["grader_sub"], SUB2, SUB3)  # every grader subagent named by the loop


@pytest.fixture
def store(tmp_path):
    from core.agents.salt import Salt
    from core.agents.store import Store
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


SIDE = {R[k] for k in ("main", "side", "side_sub1", "side_sub2")}


def adapter_events() -> list[dict]:
    """wi-o's loop sessions, the deeper subagents and wi-n's side session with its two subagents: a store small enough
    that the list (capped at sr.MAX_CANDIDATES rows) holds every run the page shows."""
    return [e for e in fx.base_events() if e["run_id"] in SIDE] + fx.wio_events() + deep_events()


def launch_events() -> list[dict]:
    return fx.wio_launch_events() + [e for e in fx.launch_events() if e["run_id"] == R["quiet_script"]]


def build(store, settings=None, *, adapter=None):
    """That store, written as the collector writes it (adapter events through _store_batch, the loop wiring's and the
    launcher's through store_launch_events)."""
    made = wn.collector.Collector(store, {}, settings=settings or fx.settings())
    made._store_batch(wn.hook_ingest._Batch(adapter if adapter is not None else adapter_events()))
    wn.collector.store_launch_events(made, launch_events())
    return made


def page_runs(store, settings=None, level="off") -> dict:
    return wo.page_runs(wn.page(store, settings, level=level)[0])


def stem(label: str) -> str:
    """A list label without the subagent type word ("#bbbbbb (Explore)" -> "#bbbbbb")."""
    return label.split(" (")[0]


# --- the fold, on both sides ------------------------------------------------------------------------------------------------
def test_a_grader_s_subagent_at_any_depth_takes_the_loop_s_name_on_the_page_and_in_the_list(store):
    made = build(store)
    runs = page_runs(store)
    labels = wo.list_labels(made)
    loop = wo.names(runs[R["loop2"]])
    assert loop == ("#bbbbbb", False, fx.BETA)
    for run_id in SUBS:  # depth 1 (no project: was its grader's "#dddddd"), 2 ("#dddddd"), 3 ("#555555")
        assert wo.names(runs[run_id]) == loop, run_id
        assert runs[run_id]["link"] == "subagent"
        assert stem(labels[run_id]) == "#bbbbbb", run_id
    assert labels[SUB2] == "#bbbbbb (Explore)"  # the type word stays the subagent's own


def test_a_renamed_loop_names_its_graders_subagents_too(store):
    settings = wo.with_labels(**{fx.BETA: "Calendar"})
    made = build(store, settings)
    runs = page_runs(store, settings)
    labels = wo.list_labels(made)
    for run_id in SUBS:
        assert wo.names(runs[run_id]) == ("Calendar", False, fx.BETA), run_id
        assert stem(labels[run_id]) == "Calendar", run_id


def test_the_nearest_user_rename_on_the_way_up_wins(store):
    """A renamed grader's subagent is named as the grader is (its rename); a subagent's own rename wins over the loop,
    and passes down to its own subagents."""
    settings = wo.with_labels(**SUB_LABEL)
    made = build(store, settings)
    runs = page_runs(store, settings)
    labels = wo.list_labels(made)
    assert wo.names(runs[RENAMED_SUB]) == ("Graders", False, fx.EVAL3)  # the grader's rename (wi-o's rule, passed down)
    assert labels[RENAMED_SUB] == "Graders"
    assert wo.names(runs[SUB3]) == ("Deep", False, EVAL5)  # its own rename
    assert labels[SUB3] == "Deep"
    assert wo.names(runs[SUB2]) == wo.names(runs[R["loop2"]])  # above the rename: still the loop's


def test_a_rename_of_an_intermediate_subagent_passes_down():
    rows = rows_of(("S3", "subagent", "S2"), ("S2", "subagent", "S1"), ("S1", "subagent", "G"), ("G", "loop", "L"),
                   ("L", None, None))
    project = {"S3": "own3", "S2": "named2", "S1": "own1", "G": "eval", "L": "loop's"}
    got = pj.named_project("S3", "subagent", "S2", project.get, lambda r: r == "L", lambda label: label == "named2",
                           pj.grader_path(rows, "S3"))
    assert got == "named2"
    assert pj.named_project("S1", "subagent", "G", project.get, lambda r: r == "L", lambda label: label == "named2",
                            pj.grader_path(rows, "S1")) == "loop's"
    both = ("named2", "eval")  # two renames on the way up: the nearest wins
    assert pj.named_project("S3", "subagent", "S2", project.get, lambda r: r == "L", lambda label: label in both,
                            pj.grader_path(rows, "S3")) == "named2"
    assert pj.named_project("S1", "subagent", "G", project.get, lambda r: r == "L", lambda label: label in both,
                            pj.grader_path(rows, "S1")) == "eval"


# --- other runs unchanged ---------------------------------------------------------------------------------------------------
def test_non_grader_subagents_keep_their_own_names(store):
    """A side session's subagents, a hidden run's subagent and a subagent of a link-"loop" run under a script that is no
    loop are named exactly as before (by their own project)."""
    made = build(store)
    runs = page_runs(store)
    labels = wo.list_labels(made)
    assert wo.names(runs[NL_SUB]) == ("#111111", False, fx.EVAL4) and labels[NL_SUB] == "#111111"
    assert wo.names(runs[R["side_sub1"]]) == ("Atlas", False, fx.ATLAS) and labels[R["side_sub1"]] == "Atlas (Explore)"
    rows = made.tracker.snapshot(fx.NOW)
    for key in ("side_sub1", "side_sub2", "grader", "loop2"):
        assert rows[R[key]].grader_path == (), key
    mixed = pj.StatusTracker().feed(fx.everything(True, True)).snapshot(fx.NOW)
    for key in ("hidden_sub", "stale_child", "side_sub1", "side_sub2"):  # wi-n's other subagents
        assert mixed[R[key]].grader_path == (), key
    assert rows[NL_SUB].grader_path == (R["loop_not_loop"], R["quiet_script"])  # a path, but its end is no loop


def test_the_page_changes_only_in_the_graders_subagents_label_fields(store, monkeypatch):
    """With the D8x step switched off (no path: wi-o's rule as it was), the page differs only in the grader
    subagents' project and project_hash at off (the renamed grader's subagent takes "Graders"), and not at all when
    masked."""
    settings = wo.with_labels(**{fx.BETA: "Calendar"})
    build(store, settings)
    now = {level: wn.page(store, settings, level=level) for level in LEVELS}
    plain = pj.named_project
    monkeypatch.setattr(pj, "named_project", lambda run_id, link, parent, project_of, is_loop, renamed, path=():
                        plain(run_id, link, parent, project_of, is_loop, renamed))
    for level in LEVELS:
        found = wo._diffs(list(now[level]), list(wn.page(store, settings, level=level)))
        for path, owner in found:
            assert owner in (*SUBS, RENAMED_SUB) and path[-1] in wo.LABEL_FIELDS, (level, path, owner)
        if level == "off":
            assert {p[-1] for p, _o in found} == {"project", "project_hash"}
            assert {o for _p, o in found} == {*SUBS, RENAMED_SUB}
        else:
            assert found == []


# --- privacy ----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("level", LEVELS)
def test_privacy_a_grader_s_subagent_shows_what_the_loop_row_shows(store, level):
    settings = wo.with_labels(**{fx.BETA: "Calendar"})
    build(store, settings)
    live, attention = wn.page(store, settings, level=level)
    runs = wo.page_runs(live)
    for run_id in SUBS:
        assert wo.names(runs[run_id]) == wo.names(runs[R["loop2"]]), (run_id, level)
    if level != "off":
        assert wo.names(runs[SUB3]) == (None, True, None)
        text = repr(live) + repr(attention)
        assert "Calendar" not in text and fx.BETA not in text and "#bbbbbb" not in text


# --- order-free, a rebuild, a refold ------------------------------------------------------------------------------------------
def test_a_child_seen_before_its_parent_folds_once_the_parent_is_known(store, monkeypatch):
    """The grader's subagents arrive first (their grader, and so the path, unknown): named by their own project. When the
    grader's events and the loop's arrive, the same collector and the same view name them by the loop. (The list reads
    a run it first read with no facts again after sr.META_RESCAN_S, its existing rule: the time is moved on past it.)"""
    everything = adapter_events()
    grader = [e for e in everything if e["run_id"] == R["grader"]]
    early = [e for e in everything if e["run_id"] != R["grader"]]
    made = wn.collector.Collector(store, {}, settings=fx.settings())
    made._store_batch(wn.hook_ingest._Batch(early))
    view = wn.view_of(store)
    before = wo.page_runs(api.live(view, "off", fx.NOW))
    labels = wo.list_labels(made)
    assert made.tracker.snapshot(fx.NOW)[SUB2].grader_path == ()
    assert stem(labels[SUB2]) == "#dddddd" and wo.names(before[SUB2])[0] == "#dddddd"  # its own, for now
    assert stem(labels[SUB3]) == "#555555"
    made._store_batch(wn.hook_ingest._Batch(grader))
    wn.collector.store_launch_events(made, launch_events())
    view.refresh(force=True)  # (the fixed clock: the view would wait for its next refresh)
    later = time.monotonic() + sr.META_RESCAN_S + 1

    class Later:  # the route's own clock only (not the process's)
        monotonic = staticmethod(lambda: later)

        def __getattr__(self, name):
            return getattr(time, name)

    monkeypatch.setattr(sr, "time", Later())
    after = wo.page_runs(api.live(view, "off", fx.NOW))
    labels = wo.list_labels(made)
    for run_id in SUBS:
        assert wo.names(after[run_id]) == wo.names(after[R["loop2"]]) == ("#bbbbbb", False, fx.BETA), run_id
        assert stem(labels[run_id]) == "#bbbbbb", run_id


def test_any_feed_order_gives_the_same_paths():
    events = fx.everything(True, True) + deep_events()
    want = {r: row.grader_path for r, row in pj.StatusTracker().feed(events).snapshot(fx.NOW).items()}
    assert want[SUB3] == (SUB2, R["grader_sub"], R["grader"], R["loop2"])
    for order in (list(reversed(events)), sorted(events, key=lambda e: e["run_id"])):
        got = {r: row.grader_path for r, row in pj.StatusTracker().feed(order).snapshot(fx.NOW).items()}
        assert got == want


def test_the_relevant_snapshot_and_the_full_one_agree(store):
    made = build(store)
    full = made.tracker.snapshot(fx.NOW)
    for run_id, row in made.tracker.snapshot(fx.NOW, relevant_only=True).items():
        assert row.grader_path == full[run_id].grader_path, run_id


def test_a_rebuild_from_the_store_names_them_alike(store):
    """The collector's rebuild from the store (after a store rewrite, such as a refold) and a fresh view (a restart)."""
    made = build(store)
    first = (page_runs(store), wo.list_labels(made))
    made.rebuild()
    second = (page_runs(store), wo.list_labels(made))
    for run_id in SUBS:
        assert wo.names(first[0][run_id]) == wo.names(second[0][run_id])
        assert first[1][run_id] == second[1][run_id]


def test_a_refold_gives_the_same_names(tmp_path):
    """wi-q's one-time refold rewrites a work-folder session's stored project to the loop repo's hash. The naming is
    applied when the page and the list are read, so the names are the same before and after it (no refold of its own)."""
    from core.agents.salt import Salt
    from core.agents.store import Store

    def refolded(event):
        if event["run_id"] in (R["grader"], SUB2) and event["type"] == "run.started":
            event = json.loads(json.dumps(event))
            event["data"]["project_label"] = fx.BETA
        return event

    out = []
    for n, fold in enumerate((lambda e: e, refolded)):
        s = Store(tmp_path / f"events{n}.sqlite3", Salt.fixed())
        try:
            made = build(s, adapter=[fold(e) for e in adapter_events()])
            runs = page_runs(s)
            out.append(({r: wo.names(runs[r]) for r in SUBS}, {r: wo.list_labels(made)[r] for r in SUBS}))
        finally:
            s.close()
    assert out[0] == out[1]
    assert set(out[0][0].values()) == {("#bbbbbb", False, fx.BETA)}


# --- the page and the --list --json row agree ---------------------------------------------------------------------------------
@pytest.mark.parametrize("labels", [{}, {fx.BETA: "Calendar"}, SUB_LABEL])
def test_the_page_and_the_list_json_name_every_run_alike(store, labels):
    """Every listed run: the list's label (as `agents_status.py --list --json` prints it) is the page's project text at
    privacy off (the list has no privacy level), with the subagent's type word."""
    settings = wo.with_labels(**labels)
    made = build(store, settings)
    runs = page_runs(store, settings)
    answer = wn.answer(wn.parts_of(made))
    code, result = tool.via_ingest(b"k", 9999, [], send=lambda *_a: ("ok", 200, answer), listing=True)
    assert code == 0
    printed = json.loads(tool.render(result, True))["agents"]
    by_label = [row["label"] for row in printed]
    listed = sr.ranked_rows(wn.parts_of(made), [])
    assert [row["label"] for _r, row in listed][:len(by_label)] == by_label
    seen = set()
    for run_id, row in listed:
        if run_id in runs:
            project = runs[run_id]["project"] or sr.NO_PROJECT
            assert stem(row["label"]) == project, run_id
            seen.add(run_id)
    assert set(SUBS) <= seen


# --- the rule's parts ---------------------------------------------------------------------------------------------------------
def rows_of(*edges) -> dict:
    return {r: pj.RunStatus(r, "working", None, "", "observed", "unknown", p, r, link) for r, link, p in edges}


def test_grader_path_walks_subagent_links_up_to_a_loop_session():
    rows = rows_of(("S2", "subagent", "S1"), ("S1", "subagent", "G"), ("G", "loop", "L"), ("L", None, None))
    assert pj.grader_path(rows, "S2") == ("S1", "G", "L")
    assert pj.grader_path(rows, "S1") == ("G", "L")
    assert pj.grader_path(rows, "G") == ()  # the session itself: wi-o's rule
    assert pj.grader_path(rows, "L") == ()
    assert pj.grader_path(rows, "missing") == ()


@pytest.mark.parametrize("edges", [
    (("S", "subagent", "G"), ("G", None, "L")),  # the parent is no link-"loop" session
    (("S", "subagent", "G"), ("G", "launch", "L")),  # any other link
    (("S", "subagent", "X"), ("X", "subagent", "G"), ("G", "side", "L")),
    (("S", "subagent", "X"), ("X", "side-session", "G"), ("G", "loop", "L")),  # a loop session only through subagents
    (("S", "subagent", "X"), ("X", None, "G"), ("G", "loop", "L")),
    (("S", "subagent", "G"),),  # the parent has no row yet (seen before it)
    (("S", "subagent", None),),
    (("S", "subagent", "G"), ("G", "loop", None)),  # a grader with no parent
    (("S", "subagent", "G"), ("G", "loop", "S")),  # forged: the loop is the subagent itself
    (("S", "subagent", "A"), ("A", "subagent", "B"), ("B", "subagent", "A")),  # a cycle
    (("S", "subagent", "S"),),
    (("S", "side", "G"), ("G", "loop", "L")),  # not a subagent
])
def test_grader_path_is_empty_off_the_rule(edges):
    assert pj.grader_path(rows_of(*edges), "S") == ()


def test_grader_path_is_bounded():
    depth = pj.MAX_FAMILY_DEPTH
    rows = rows_of(*[(f"S{i}", "subagent", f"S{i + 1}") for i in range(depth + 1)], (f"S{depth + 1}", "loop", "L"))
    # from S1: MAX_FAMILY_DEPTH parents up to the loop's session, then the loop
    assert pj.grader_path(rows, "S1") == tuple(f"S{i}" for i in range(2, depth + 2)) + ("L",)
    assert pj.grader_path(rows, "S0") == ()  # one hop deeper than the bound


@pytest.mark.parametrize("link, path, loop, renamed, want", [
    ("subagent", ("G", "L"), True, (), "loop's"),
    ("subagent", ("X", "G", "L"), True, (), "loop's"),
    ("subagent", ("G", "L"), False, (), "own"),  # the path's end is no loop
    ("subagent", ("G", "L"), True, ("own",), "own"),  # its own rename wins
    ("subagent", ("G", "L"), True, ("eval",), "eval"),  # the session's rename passes down
    ("subagent", ("L",), True, (), "own"),  # too short to name a session
    ("subagent", (), True, (), "own"),  # no path: as before
    ("side", ("G", "L"), True, (), "own"),  # only a subagent takes the path
])
def test_named_project_with_a_path(link, path, loop, renamed, want):
    project = {"R": "own", "X": "mid", "G": "eval", "L": "loop's"}
    got = pj.named_project("R", link, "G", project.get, lambda r: loop and r == "L", lambda label: label in renamed, path)
    assert got == want


def test_the_run_detail_names_a_grader_s_subagents_by_the_loop(store):
    build(store)
    view = wn.view_of(store)
    detail = api.run_detail(view, R["grader"], "off", fx.NOW)
    children = {c["run_id"]: c for c in detail["children"]}
    assert wo.names(children[R["grader_sub"]]) == wo.names(detail["run"]) == ("#bbbbbb", False, fx.BETA)
    deep = api.run_detail(view, SUB3, "off", fx.NOW)["run"]
    assert wo.names(deep) == ("#bbbbbb", False, fx.BETA)


def test_without_a_row_a_subagent_is_named_by_its_own_project(store):
    """An alert names its run without a row: no path, its own project. A loop's family never alerts
    (pj.attention_rows) once its session is known; a grader's subagent that fails before its grader's events arrive
    could, and its toast keeps its own project (a known gap, in the report)."""
    build(store)
    view = wn.view_of(store)
    view.refresh()
    with view._lock:
        assert api._names(view, view.state(), SUB2, "off")["project"] == "#dddddd"


def test_the_path_is_built_from_the_resolved_edges():
    """A session filed under the loop only by its latest run.info (its envelope names no parent): the path follows the
    resolved edge, as the families do."""
    loop, grader, sub = fx.RUNS["loop2"], fx.cc(40), fx.cc(40, "agent-x1")
    info = da._event("run.info", kind="claude-code", key=f"{grader}:info", ts=fx.at(500), run=grader,
                     data={"desktop_id": da.demo_desktop_id(40)}, source="claude.desktop-index", parent=loop, link="loop")
    events = [da.started(grader, fx.at(600), project=fx.EVAL1), info,
              da.started(sub, fx.at(300), parent=grader, link="subagent"), da.usage(sub, fx.at(10), 1, parent=grader)]
    rows = pj.StatusTracker().feed(events).snapshot(fx.NOW)
    assert (rows[grader].link, rows[grader].parent_run_id) == ("loop", loop)
    assert rows[sub].grader_path == (grader, loop)
