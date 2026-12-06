"""Stage 5.1 HR: "Hide this run". Which runs the hide marks take off the live board.

A run whose end the collector never heard can stay "working" (and "may be stuck") for hours, or for as long as the Claude
app's registry says busy. The user hides it from its Run details; the collector keeps a mark (run id, the time it was
hidden: agents_settings.with_hidden_run, in agents-hidden-runs.json) and nothing in the store changes.

Pure: it reads the status rows the board, the attention list, the alerts, Your turn and the stuck list are derived from
(projections.StatusTracker) plus the marks and the tracker's meaningful activity map, and keeps no state. A run is hidden
while
  * it has a mark, and
  * nothing MEANINGFUL happened after the mark in it or in any run under it, in the whole store (the tracker's
    meaningful_family_activity, so a child that has since ended still counts; review R1). Meaningful (fix round M1,
    projections.meaningful_activity): any transcript, hook, tool, turn or script activity, a hook's observation, a
    registry observation that CHANGES the status (a rewrite repeating it, or a reopening to the status in force before
    an end, is none), a run.info the source stamped. An older one arriving late does not count. Like the stale rule, it
    depends only on source timestamps, so a restart, a reconnect or a rebuild derives the same answer.
Every run under a hidden run is hidden with it: hiding a family's root hides the family's rows (the brief: a child with
newer activity comes back with its root shown). "Under" is the family edge (parent_run_id, walked down, cycle-safe)
and, for the hidden run itself, every row whose root_run_id names it (a child whose parent row is missing).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from . import projections as pj

MAX_LISTED = 200  # the live answer's Hidden list: as many as agents_settings.MAX_HIDDEN_RUNS, so every mark in force is
#   listed and Run details can always tell a hidden run (review R4); the count is exact all the same


def family_index(rows: Mapping[str, pj.RunStatus]) -> tuple[dict, dict]:
    """(parent -> its children, root -> the rows rooted at it), built once per answer (each subtree is then a short
    walk, never a pass over every row per mark)."""
    kids: dict[str, list[str]] = {}
    rooted: dict[str, list[str]] = {}
    for run_id, row in rows.items():
        if row.parent_run_id is not None and row.parent_run_id != run_id:
            kids.setdefault(row.parent_run_id, []).append(run_id)
        if row.root_run_id != run_id:
            rooted.setdefault(row.root_run_id, []).append(run_id)
    return kids, rooted


def subtree(rows: Mapping[str, pj.RunStatus], run_id: str, index: tuple | None = None) -> set[str]:
    """The run and every run under it in `rows` (empty when the run is not in them): its children by the family edge,
    theirs, and so on, and, for the run itself, every row that names it as its root (a child whose parent row is missing:
    pruned, not seen yet). Cycle-safe (forged data). `index`: family_index(rows) when the caller has it."""
    if run_id not in rows:
        return set()
    kids, rooted = index if index is not None else family_index(rows)
    out: set[str] = set()
    todo = [run_id, *rooted.get(run_id, ())]
    while todo:
        node = todo.pop()
        if node in out:
            continue
        out.add(node)
        todo.extend(kids.get(node, ()))
    return out


def newest_activity(activity: Mapping[str, str], runs: Iterable[str]) -> str:
    """The newest meaningful activity of `runs` and everything under each in the store ("" when none). `activity`: the
    tracker's _meaningful_activity()."""
    return max((activity.get(r, "") for r in runs), default="")


def hidden_marks(rows: Mapping[str, pj.RunStatus], marks: Iterable,
                 activity: Mapping[str, str]) -> list[tuple[str, str]]:
    """The marks in force now: (run id, hidden at) of each marked run in `rows` whose subtree did nothing meaningful after
    its mark, newest mark first. `activity`: the tracker's _meaningful_activity() (over EVERY run, not only `rows`)."""
    marks = tuple(marks)
    out = []
    index = family_index(rows) if marks else ({}, {})
    for mark in marks:
        run_id, at = mark[0], mark[1]
        tree = subtree(rows, run_id, index)
        if tree and newest_activity(activity, tree) <= at:
            out.append((run_id, at))
    out.sort(key=lambda m: (m[1], m[0]), reverse=True)
    return out


def marks_to_keep(marks: Iterable, activity: Mapping[str, str], known) -> tuple:
    """Fix round M2: the marks still worth keeping before a new one is added (so the bound never pushes out a run that is
    still hidden): the run is still in the tracker (`known(run_id)`) and did nothing meaningful after its mark. A run that
    has left the board (ended) keeps its mark: a reopening to the same status must not bring it back."""
    return tuple(mark for mark in marks if known(mark[0]) and activity.get(mark[0], "") <= mark[1])


def hidden_ids(rows: Mapping[str, pj.RunStatus], marks: Iterable, activity: Mapping[str, str]) -> frozenset:
    """Every run the marks in force take off: each hidden run and every run under it."""
    marks = tuple(marks)
    if not marks:
        return frozenset()  # (the usual case: no walk at all)
    out: set[str] = set()
    index = family_index(rows)
    for run_id, _at in hidden_marks(rows, marks, activity):
        out |= subtree(rows, run_id, index)
    return frozenset(out)


def visible(rows: Mapping[str, pj.RunStatus], hidden: frozenset) -> dict[str, pj.RunStatus]:
    """`rows` without the hidden runs (the same objects: nothing is copied)."""
    return {run_id: row for run_id, row in rows.items() if run_id not in hidden} if hidden else dict(rows)
