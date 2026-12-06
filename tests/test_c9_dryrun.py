"""Stage 5.1 C9 prep: the whole loop flow end to end, with no real model (docs/briefs/s5-c9-dryrun.md).

The REAL collector code (the launcher's LoopWiring, through C5b's harness) drives clones of the REAL loop repos,
mc-loop-pipeline and mc-loop-calendar (required) and mc-loop-tests (optional: its cases skip without it), cloned from
beside this checkout into pytest's temp folders (never written: the pipeline and the tests loop at their HEAD with
`git clone --local --no-hardlinks`, the calendar at the reviewed commit only, see clone_at). Nothing reaches a real
claude: the proposer is played by the test (it edits harness/ in the sparse worktree the wiring made, then writes a CLI
result), and every eval runs for real (python -I on the frozen grader's export) with the loop's OWN fake model
(MC_LOOP_FAKE_MODEL=1, honoured only under pytest).

How a fake shows a gain without a loop-repo change: every fake is steered per eval run by an existing variable, which the
test sets at each eval spawn from what the candidate's harness says (a `fake: better` line in a skill file):
- pipeline: MC_LOOP_FAKE_SOLUTIONS names a folder of solutions (copied from a local reference folder outside every repo,
  see reference_dir: correct ones for 5 of the 8 unseen tasks and 1 check task) or an empty one (every task gets the
  fake's stub, which scores 0);
- calendar: MC_LOOP_FAKE_PLAN is `copy` (copy last week, the baseline's own plan) or `malformed` (a reply that is not JSON,
  which scores 0). So the start version plays a scheduler that answers badly, and a better harness one that copies;
- tests: MC_LOOP_FAKE_TESTS names a folder of <module>.py test files (the reference suites of 5 of the 16 unseen modules
  and 1 check module, copied from a local folder outside every repo, see reference_dir_of_tests_loop) or an empty one
  (every module gets the fake's stub test, which passes on anything and kills no mutant: 0).

The calendar data is synthetic only (tests/synth.py's helpers of the loop repo, over a longer range): the user's morning
step (plan §10a item 7) is rehearsed in the clone: data/private/ files, data/split.py with this python, counts-only output,
then a commit of data/, immutable/holdout/ and loop.json (never data/private/), which the loop then pins.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import statistics
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

import children
from core.agents import launcher, loop_runner as lr, loop_wiring, loops
from core.agents import loop_gates
from loop_wiring_harness import LH, events_of, git, state_doc
from test_agents_b7 import ALICE, CLI, commit_files, make_repo, result

ROOT = Path(__file__).resolve().parent.parent
NAMES = {"pipeline": "mc-loop-pipeline", "calendar": "mc-loop-calendar", "tests": "mc-loop-tests"}
REQUIRED = ("pipeline", "calendar")  # the tests loop is optional: its cases skip when it is not beside them


def _is_loop_repo(folder: Path) -> bool:
    return (folder / ".git").exists() and (folder / "loop.json").is_file()


def _repos_dir() -> Path | None:
    """The folder holding the required loop repos: the nearest parent of this checkout that has them side by side."""
    for folder in ROOT.parents:
        if all(_is_loop_repo(folder / NAMES[key]) for key in REQUIRED):
            return folder
    return None


REPOS = _repos_dir()
PRESENT = tuple(k for k in NAMES if REPOS is not None and _is_loop_repo(REPOS / NAMES[k]))  # the loops this run drives
NO_TESTS_LOOP = "the tests loop repo mc-loop-tests is not beside the other loop repos (this machine has no tests loop)"
pytestmark = [pytest.mark.skipif(REPOS is None, reason="the loop repos mc-loop-pipeline and mc-loop-calendar are not "
                                                       "beside this checkout (this machine has no C9 loops)"),
              pytest.mark.timeout(600)]


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):  # second review L6: APPDATA too
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- git, clones -------------------------------------------------------------------------------------------------------------
def _git_env(scratch: Path) -> dict:
    """No GIT_ variables from outside, no system or global config (an empty global file): what the user's own git config
    says never changes a clone."""
    empty = scratch / "empty-gitconfig"
    empty.parent.mkdir(parents=True, exist_ok=True)
    empty.write_bytes(b"")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(empty), GIT_TERMINAL_PROMPT="0")
    return env


def _run_git(cwd: Path | None, args: list[str], scratch: Path, timeout: float = 120) -> str:
    argv = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=", "-c", "core.autocrlf=false", *args]
    done = children.run(argv, cwd=cwd, env=_git_env(scratch), capture_output=True, timeout=timeout)
    assert done.returncode == 0, (args[:2], done.stderr.decode(errors="replace")[-400:])
    return done.stdout.decode().strip()


def clone(src: Path, dest: Path) -> Path:
    """A local clone (objects copied, never hard-linked), checked out with LF kept as committed. Reads `src` only."""
    _run_git(None, ["clone", "-q", "--local", "--no-hardlinks", "--config", "core.autocrlf=false", str(src), str(dest)],
             dest.parent)
    assert _run_git(dest, ["rev-parse", "HEAD"], dest.parent) == _run_git(src, ["rev-parse", "HEAD"], dest.parent)
    return dest


def snapshot(src: Path, commit: str, dest: Path) -> Path:
    """A bare repo holding only `commit` of `src` and its history, as refs/heads/main (HEAD). The real loop repos are
    touched only here, and only read (rev-parse, then a fetch FROM them); every clone below comes from a snapshot, so
    the guards check the snapshots, which nothing else writes, and a live loop moving the real repos' own refs (its
    mc-loop/* branches, the active mirror) during a run can't fail them (planner, 2026-11-24)."""
    sha = _run_git(src, ["rev-parse", "--verify", f"{commit}^{{commit}}"], dest.parent)
    _run_git(None, ["init", "-q", "--bare", str(dest)], dest.parent)
    _run_git(dest, ["fetch", "-q", "--no-tags", str(src), f"{sha}:refs/heads/main"], dest.parent)
    _run_git(dest, ["symbolic-ref", "HEAD", "refs/heads/main"], dest.parent)
    return dest


def refs_of(repo: Path, scratch: Path) -> str:
    return _run_git(repo, ["for-each-ref", "--format=%(objectname) %(refname)"], scratch)


CALENDAR_COMMIT = "9496f73"  # the calendar loop repo as reviewed, before any real split is committed: c3fd218 plus the C9
# laid-in fixed events grader and the pooled eval (branch c9/grader-fixed-dryrun; the same grader as main's pin e7d7ed7,
# without the real split)
TOY_FILE = re.compile(r"(data/(train|dev)|immutable/holdout)/(q\d\d\.json|\.gitkeep|README)")


def clone_at(src: Path, commit: str, dest: Path) -> Path:
    """Only `commit` and its history, fetched into a new repo (no branches, no tags, nothing newer from `src`), then
    checked out. Refused when any day or unseen file in that history is not one of the template's toy ones."""
    sha = _run_git(src, ["rev-parse", "--verify", f"{commit}^{{commit}}"], dest.parent)
    _run_git(None, ["init", "-q", str(dest)], dest.parent)
    _run_git(dest, ["fetch", "-q", "--no-tags", str(src), sha], dest.parent)
    seen = set(_run_git(dest, ["log", "--format=", "--name-only", sha, "--", "data/train", "data/dev",
                               "immutable/holdout"], dest.parent).split())
    others = sorted(p for p in seen if not TOY_FILE.fullmatch(p))
    if others:
        pytest.fail(f"refused: {len(others)} day or unseen file(s) other than the template's toy ones are in the history "
                    f"of {commit} (they could be the user's real days); the dry run never checks those out")
    _run_git(dest, ["config", "core.autocrlf", "false"], dest.parent)
    _run_git(dest, ["checkout", "-q", "-b", "main", sha], dest.parent)
    assert _run_git(dest, ["rev-parse", "HEAD"], dest.parent) == sha
    return dest


# --- the synthetic calendar (the loop repo's own helpers, a longer range) ----------------------------------------------------
FIRST = date(2026, 6, 29)  # a Monday; the split's last day is 2026-11-08 (13 days before the export date, 2026-11-21)
LAST = date(2026, 11, 22)


def load_synth(repo: Path):
    """The calendar loop repo's tests/synth.py (synthetic Outlook calendars, every title marked ZQX), from the clone."""
    found = importlib.util.spec_from_file_location("c9_loop_synth", repo / "tests" / "synth.py")
    module = importlib.util.module_from_spec(found)
    found.loader.exec_module(module)
    return module


def synthetic_calendar(synth, jumpy: frozenset[int] = frozenset()) -> str:
    """About five months of a student's week: lectures and standups (recurring, fixed), pset work Mon-Thu at an hour that
    moves (so copying last week misses some of it), gym on irregular days, a Saturday project block and a Sunday club
    (no rule: "other"). Every title carries synth.MARKER."""
    m, et, ev = synth.MARKER, synth.et, []
    ev.append(synth.vevent("lect", f"Lecture algorithms {m}lect", start=et(FIRST, 10), end=et(FIRST, 11),
                           rrule="FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20261130T235959Z"))
    ev.append(synth.vevent("stand", f"Standup {m}stand", start=et(FIRST, 9), end=et(FIRST, 9, 15),
                           rrule="FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;UNTIL=20261130T235959Z"))
    day, n = FIRST, 0
    while day <= LAST:
        n += 1
        k = (day - FIRST).days
        if day.weekday() in jumpy:  # 4 h of pset that swaps 11-15 and 19-23 each week: last week's copy misses all of it
            hour = 11 if (k // 7) % 2 == 0 else 19
            ev.append(synth.vevent(f"pset{n}", f"Pset work {m}pset{n}", start=et(day, hour), end=et(day, hour + 4)))
        elif day.weekday() < 4:
            hour = 14 + (k * 7 // 3) % 3
            ev.append(synth.vevent(f"pset{n}", f"Pset work {m}pset{n}", start=et(day, hour), end=et(day, hour + 2)))
        if (k * 5) % 7 in (1, 3, 4):
            ev.append(synth.vevent(f"gym{n}", f"gym {m}gym{n}", start=et(day, 18), end=et(day, 19)))
        if day.weekday() == 5:
            ev.append(synth.vevent(f"proj{n}", f"Project report draft {m}proj{n}", start=et(day, 11), end=et(day, 13)))
        if day.weekday() == 6:
            ev.append(synth.vevent(f"read{n}", f"Reading club {m}read{n}", start=et(day, 15), end=et(day, 17)))
        day += timedelta(days=1)
    return synth.calendar(ev)


# --- the prepared clones (once per module) -----------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def prepared(tmp_path_factory):
    """Clones of the loop repos (the tests loop's when present); in the calendar clone, the user's morning step with
    synthetic files, committed."""
    base = tmp_path_factory.mktemp("c9-src")
    snaps = {"pipeline": snapshot(REPOS / NAMES["pipeline"], "HEAD", base / "snap-pipeline"),
             "calendar": snapshot(REPOS / NAMES["calendar"], CALENDAR_COMMIT, base / "snap-calendar")}
    if "tests" in PRESENT:
        snaps["tests"] = snapshot(REPOS / NAMES["tests"], "HEAD", base / "snap-tests")
    refs = {k: refs_of(snap, base) for k, snap in snaps.items()}
    pipe = clone(snaps["pipeline"], base / "pipeline")
    tests_loop = clone(snaps["tests"], base / "tests") if "tests" in snaps else None
    cal = clone_at(snaps["calendar"], "main", base / "calendar")  # never the user's real days
    synth = load_synth(cal)
    split, status_before, staged = morning_split(cal, synthetic_calendar(synth), synth, base)
    heads = {k: _run_git(snap, ["rev-parse", "HEAD"], base) for k, snap in snaps.items()}
    return {"pipe": pipe, "cal": cal, "tests": tests_loop, "split": split, "staged": staged,
            "status_before": status_before,
            "cal_commit": _run_git(cal, ["rev-parse", "HEAD"], base), "synth": synth, "heads": heads,
            "refs": refs, "snaps": snaps}


def morning_split(cal: Path, ics: str, synth, base: Path):
    """The user's morning step in a clone: data/private/ files, data/split.py with this python, then a commit of data/,
    immutable/holdout/ and loop.json (never data/private/). Returns the split's result, the status before and the staged
    paths."""
    private = cal / "data" / "private"
    private.mkdir(parents=True, exist_ok=True)
    (private / "calendar.ics").write_bytes(ics.encode("utf-8"))
    (private / "rules.toml").write_bytes(synth.RULES.encode("utf-8"))
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "MC_LOOP_"))}
    home = base / "home"  # review L5: the split runs with a temp home, like the tests' own children
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        (home / name.lower()).mkdir(parents=True, exist_ok=True)
        env[name] = str(home / name.lower())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    split = children.run([sys.executable, str(cal / "data" / "split.py")], cwd=cal, env=env, capture_output=True,
                         timeout=300)
    assert split.returncode == 0, split.stderr.decode("utf-8", "replace")[-400:]  # review L6: fail here, not later
    status_before = _run_git(cal, ["status", "--porcelain", "--untracked-files=all"], base)
    _run_git(cal, ["add", "--", "data", "immutable/holdout", "loop.json"], base)
    staged = _run_git(cal, ["diff", "--cached", "--name-only"], base).split("\n")
    _run_git(cal, ["-c", "user.name=c9", "-c", "user.email=c9@example.invalid", "-c", "commit.gpgsign=false", "commit",
                   "-q", "--no-verify", "-m", "data: synthetic calendar split (C9 dry run)"], base)
    return split, status_before, staged


def test_a_snapshot_holds_one_commit_and_ignores_later_moves_of_the_source(tmp_path):
    """Planner (2026-11-24): a live loop moving the real repo's refs during a full run must not fail the guards."""
    src = tmp_path / "src"
    make_repo(src, {"loop.json": "{}"})
    first = git(src, "rev-parse", "HEAD")
    commit_files(src, {"later.txt": "x"})
    snap = snapshot(src, first, tmp_path / "snap")
    before = refs_of(snap, tmp_path)
    assert before == f"{first} refs/heads/main" and _run_git(snap, ["rev-parse", "HEAD"], tmp_path) == first
    git(src, "branch", "mc-loop/active")  # what a live loop does to the real repo
    commit_files(src, {"even-later.txt": "y"})
    assert refs_of(snap, tmp_path) == before
    assert (clone(snap, tmp_path / "c") / "loop.json").is_file() and not (tmp_path / "c" / "later.txt").exists()


def test_the_calendar_clone_refuses_a_history_with_days_that_are_not_the_toy_ones(tmp_path):
    src = tmp_path / "src"
    make_repo(src, {"loop.json": "{}", "data/train/q01.json": "{}", "immutable/holdout/README": "x"})
    toy = git(src, "rev-parse", "HEAD")
    assert (clone_at(src, toy, tmp_path / "ok") / "data" / "train" / "q01.json").is_file()
    commit_files(src, {"data/dev/2026-11-02.json": "{}"})
    git(src, "rm", "-q", "data/dev/2026-11-02.json")
    git(src, "commit", "-q", "-m", "gone again, still in the history")
    with pytest.raises(pytest.fail.Exception, match="refused: 1 day or unseen file"):
        clone_at(src, git(src, "rev-parse", "HEAD"), tmp_path / "refused")
    assert not (tmp_path / "refused" / "data").exists()  # nothing checked out


# --- the morning step (plan §10a item 7), rehearsed --------------------------------------------------------------------------
SPLIT_LINE_PREFIXES = ("export date: ", "calendar: ", "rules: ", "days: ", "blocks on those days: ", "dataset version: ",
                       "note: ",  # e.g. "1 tasks have blocks after their rules deadline" (synth.RULES' old deadline)
                       "wrote data/train, data/dev, immutable/holdout, data/dataset.json and the counts in loop.json")


def test_the_calendar_split_prints_counts_only_and_gives_the_loops_split_sizes(prepared):
    split, cal, synth = prepared["split"], prepared["cal"], prepared["synth"]
    out, err = split.stdout.decode("utf-8"), split.stderr.decode("utf-8")
    assert split.returncode == 0 and err == "", err[-400:]
    lines = [line for line in out.splitlines() if line]
    assert lines and all(line.startswith(SPLIT_LINE_PREFIXES) for line in lines), lines
    # counts only: no title (each holds the marker) and no title word reaches the output
    assert synth.MARKER not in out and not re.search(r"(?i)pset work|reading club|lecture|standup|project report draft",
                                                     out)
    assert "days: 60 practice, 30 check, 12 unseen " in out
    loop = json.loads(_run_git(cal, ["show", "HEAD:loop.json"], cal.parent))
    assert loop["splits"] == {"train": 60, "dev": 30, "holdout": 12}
    assert loops.parse_loop_spec(json.dumps(loop).encode()).splits == {"train": 60, "dev": 30, "holdout": 12}


def test_the_morning_commit_holds_data_holdout_and_loop_json_never_the_private_folder(prepared):
    cal, synth = prepared["cal"], prepared["synth"]
    assert all(p == "loop.json" or p.startswith(("data/", "immutable/holdout/")) for p in prepared["staged"])
    assert not any(p.startswith("data/private") for p in prepared["staged"])
    assert "data/private" not in prepared["status_before"]  # git-ignored before the add
    _run_git(cal, ["check-ignore", "-q", "data/private/calendar.ics"], cal.parent)
    files = _run_git(cal, ["ls-tree", "-r", "--name-only", "HEAD"], cal.parent).split("\n")
    assert not any(p.startswith("data/private/") for p in files)
    assert sum(1 for p in files if re.fullmatch(r"data/train/\d{4}-\d\d-\d\d\.json", p)) == 60
    assert sum(1 for p in files if re.fullmatch(r"data/dev/\d{4}-\d\d-\d\d\.json", p)) == 30
    assert sum(1 for p in files if re.fullmatch(r"immutable/holdout/\d{4}-\d\d-\d\d\.json", p)) == 12
    for name in [p for p in files if p.startswith(("data/", "immutable/holdout/")) and p.endswith(".json")]:
        assert synth.MARKER not in (cal / name).read_text(encoding="utf-8"), name  # no raw title in a committed file
    assert _run_git(cal, ["status", "--porcelain"], cal.parent) == ""  # only data/private/ left, and it is ignored


def test_the_pipeline_loop_is_haiku_with_its_band_and_8_unseen_tasks(prepared):
    spec = loops.parse_loop_spec((prepared["pipe"] / "loop.json").read_bytes())
    assert (spec.eval_model, spec.headroom, spec.splits["holdout"], spec.runs_candidate_code) == ("haiku", (0.3, 0.7),
                                                                                                    8, True)
    cal = loops.parse_loop_spec((prepared["cal"] / "loop.json").read_bytes())
    assert (cal.eval_model, cal.headroom, cal.runs_candidate_code) == ("haiku", (0.3, 0.7), False)


def test_the_tests_loop_is_haiku_with_its_band_16_unseen_modules_and_runs_candidate_code(prepared):
    if prepared["tests"] is None:
        pytest.skip(NO_TESTS_LOOP)
    spec = loops.parse_loop_spec((prepared["tests"] / "loop.json").read_bytes())
    assert (spec.name, spec.eval_model, spec.headroom, spec.splits, spec.runs_candidate_code) == (
        "tests", "haiku", (0.3, 0.7), {"train": 16, "dev": 8, "holdout": 16}, True)
    assert (spec.primary, spec.direction, spec.item_noun, spec.item_noun_plural) == ("kill_rate", "max", "module",
                                                                                     "modules")


# --- the fakes, steered per eval --------------------------------------------------------------------------------------------
# The pipeline's better answers (correct ones for 5 of its 8 unseen tasks: 5 changed items, the fewest the paired gate can
# pass on; and one check task, so a better version also beats its parent on the check tasks) live OUTSIDE every repo (second
# review M2: no answer text in the dashboard): a local folder of <task>.py files named by MC_LOOP_REFERENCE_DIR, by default
# mc-loop-fixtures/pipeline-dryrun-v2 beside the loop repos. Without it, the pipeline flow runs up to its first try and skips.
def reference_dir() -> Path | None:
    named = os.environ.get("MC_LOOP_REFERENCE_DIR")
    folder = Path(named) if named else (REPOS / "mc-loop-fixtures" / "pipeline-dryrun-v2" if REPOS else None)
    return folder if folder is not None and folder.is_dir() and any(folder.glob("*.py")) else None


NO_REFERENCE = ("no pipeline reference answers (set MC_LOOP_REFERENCE_DIR to a folder of <task>.py files, or create "
                "mc-loop-fixtures/pipeline-dryrun-v2 beside the loop repos): the steps with a gain are skipped")
BETTER = "fake: better"


# The tests loop's better answers: the reference suites (one <module>.py each, kept outside every repo, never copied
# into one) of 5 of its 16 unseen modules and of 1 check module, chosen by name; Steer copies only these into pytest's
# tmp folder. A module with no file gets the fake's stub test (it kills no mutant: score 0). The folder is named by
# MC_LOOP_TESTS_REFERENCE_DIR, by default mc-loop-fixtures/tests-loop beside the loop repos.
TESTS_BETTER = ("cost-rate", "glob-simple", "grade-curve", "ip-range", "price-values",  # unseen (immutable/holdout)
                "base-digits")  # check (data/dev)


def reference_dir_of_tests_loop() -> Path | None:
    named = os.environ.get("MC_LOOP_TESTS_REFERENCE_DIR")
    folder = Path(named) if named else (REPOS / "mc-loop-fixtures" / "tests-loop" if REPOS else None)
    if folder is None or not folder.is_dir():
        return None
    return folder if all((folder / f"{name}.py").is_file() for name in TESTS_BETTER) else None


NO_TESTS_REFERENCE = ("no tests-loop reference suites (set MC_LOOP_TESTS_REFERENCE_DIR to a folder of <module>.py "
                      "files, or create mc-loop-fixtures/tests-loop beside the loop repos): the steps with a gain are "
                      "skipped")


class Steer:
    """At each eval spawn, reads the candidate's exported harness: with a `fake: better` line the fakes answer well
    (pipeline: the solutions folder; calendar: copy last week; tests: the reference suites), else badly (no solutions;
    a malformed reply; no test files, so every module gets the stub). `pick` names the only files copied (None: all)."""

    def __init__(self, tmp: Path, reference: Path | None, bad_plan: str = "malformed",
                 pick: tuple[str, ...] | None = None):
        self.bad_plan = bad_plan  # the calendar's answer without the marker (planner item 3: `copy` scores inside the band)
        self.good, self.none = tmp / "fake-solutions", tmp / "fake-none"
        self.good.mkdir()
        self.none.mkdir()
        sources = () if reference is None else (reference.glob("*.py") if pick is None else
                                                 [reference / f"{n}.py" for n in pick])
        for source in sources:  # copied, so the fake never reads the folder itself
            (self.good / source.name).write_bytes(source.read_bytes())
        self.evals: list[dict] = []

    def __call__(self, argv, env) -> None:
        if argv[0] != sys.executable:
            return  # a proposer (the played CLI)
        harness = Path(argv[argv.index("--harness") + 1])
        better = any(BETTER in p.read_text(encoding="utf-8") for p in harness.rglob("*.md"))
        env["MC_LOOP_FAKE_SOLUTIONS"] = str(self.good if better else self.none)
        env["MC_LOOP_FAKE_PLAN"] = "copy" if better else self.bad_plan
        env["MC_LOOP_FAKE_TESTS"] = str(self.good if better else self.none)
        self.evals.append({"split": argv[argv.index("--split") + 1], "repeat": int(argv[argv.index("--repeat") + 1]),
                           "better": better, "cli": argv[argv.index("--cli") + 1],
                           "fake": (env.get("MC_LOOP_FAKE_MODEL"), env.get("PYTEST_CURRENT_TEST"))})


def proposer(plan: list[bool]):
    """The played proposer: the i-th proposal adds harness/skills/c9-<pid>.md, saying `fake: better` when plan[i]."""
    turns = iter(plan)

    def play(h: LH, spawned: dict) -> None:
        better = next(turns)
        skill = Path(spawned["cwd"]) / "harness" / "skills" / f"c9-{spawned['pid']}.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(f"# C9 dry run\n{BETTER if better else 'fake: same'}\n", encoding="utf-8")
        h.jobs.finish(spawned["pid"], result(session_id=None, total_cost_usd=0.05))
    return play


# --- the Hello summaries -------------------------------------------------------------------------------------------------
def money(value: float) -> str:
    return f"${value:,.2f}"


def check_launch_summary(prepared: dict, spec: loops.LoopSpec, repeats: int, head: str, iterations: int) -> list[str]:
    lines = prepared["summary"].split("\n")
    noun, n = spec.item_noun_plural, spec.splits
    # every line a user reads is printable ASCII, under the 300-character cut (a line AT the cut was cut short)
    assert all(0 < len(line) < 300 and all(" " <= c <= "~" for c in line) for line in lines), \
        [line for line in lines if len(line) >= 300]
    assert lines[0] == "Start an improvement loop (needs Windows Hello)"
    assert f"Start version: 1 at commit {head}" in lines
    assert (f"Setup, first: score version 1 once on the practice {noun}, 3 times on the check {noun} (to measure the "
            f"noise) and {'once' if repeats == 1 else f'{repeats} times'} on the unseen {noun}") in lines
    if repeats == 1:
        assert f"Runs per version: 1 on the unseen {noun}" in lines
    else:
        assert (f"Runs per version: {repeats} on the unseen {noun} (the starting version too); each "
                f"{spec.item_noun}'s score is its average, and the {spec.item_noun}-by-{spec.item_noun} check is "
                f"added") in lines
    assert not any(line.startswith("Warning:") for line in lines)  # 8, 12 and 16 unseen items: the paired check can pass
    per = lr.EVAL_ITEM_USD[spec.eval_model]  # the cost line, by hand: x 3 on the check items, x R on the unseen ones
    practice, check, unseen = (round(per * n[s], 6) for s in ("train", "dev", "holdout"))
    setup = practice + 3 * check + repeats * unseen
    per_try = lr.PROPOSE_ESTIMATE_USD + practice + check + repeats * unseen
    assert (f"Cost estimate (list prices): setup about {money(setup)}; each try at most about {money(per_try)}, of "
            f"which {money(repeats * unseen)} is the unseen {noun} ({repeats} x {money(unseen)})") in lines
    technical = lines.index("Technical:")  # C9 fix round U-14: the technical lines last, under their heading
    if spec.runs_candidate_code:
        assert lines[1] == f"It runs agent-written code up to {iterations} times."
        assert lines.index(f"Class: any-command. It runs code steered by an agent up to {iterations} times.") > technical
    else:
        assert lines[1].startswith("It runs no agent-written code: ")
        assert lines.index("Class: no commands. The writer only reads and edits harness/; the grader runs the frozen "
                           "grader.") > technical
    assert f"Models: writer {spec.proposer_model}, grader {spec.eval_model}" in lines  # U-5: the setup's words
    assert any(line.startswith(f"Grader pin: {head} (grader hash ") for line in lines)
    assert prepared["may_run_commands"] is spec.runs_candidate_code
    return lines


# --- the flow, for each loop and R = 1, 2 ------------------------------------------------------------------------------------
ITERATIONS = 2
TESTS_EVAL_TIMEOUT = 600.0  # the tests loop runs real sandboxed pytest per mutant and decoy (8bac768: setup ~213 s)


@pytest.mark.parametrize("repeats", [1, 2])
@pytest.mark.parametrize("which", ["pipeline", "calendar",
                                   pytest.param("tests", marks=pytest.mark.timeout(1800))])  # 8bac768: 455-507 s; TS: 770 s under -n 8
def test_the_loop_flow_end_to_end_with_fakes(tmp_path, tmp_path_factory, prepared, which, repeats):
    if which not in PRESENT:
        pytest.skip(NO_TESTS_LOOP)
    if which == "tests":  # its grader refuses a scratch slot whose permission rule passes 200 characters (task.py's
        tmp_path = tmp_path_factory.mktemp("c9t")  # allowed_rules), and the eval's slots sit under tmp_path/store/...
    sources = {"pipeline": prepared["pipe"], "calendar": prepared["cal"], "tests": prepared["tests"]}
    paths = {k: clone(sources[k], tmp_path / k) for k in PRESENT}
    reference = {"pipeline": reference_dir, "tests": reference_dir_of_tests_loop}.get(which, lambda: None)()
    steer = Steer(tmp_path, reference, pick=TESTS_BETTER if which == "tests" else None)
    h = LH(tmp_path, loop_dir=paths[which], loop_name=NAMES[which],
           more_repos=tuple((paths[k], NAMES[k]) for k in PRESENT if k != which))
    h.jobs.on_spawn = steer
    if which == "tests":
        h.jobs.eval_timeout = TESTS_EVAL_TIMEOUT
    spec = loops.parse_loop_spec((paths[which] / "loop.json").read_bytes())
    head = h.head()
    if which == "calendar":
        assert head == prepared["cal_commit"]  # the morning commit is the one pinned

    # 1. options: every loop repo present, no problem sentence; R from 1 to 3
    options = h.wiring.options({"privacy": "off"})
    by_name = {r["name"]: r for r in options["repos"]}
    assert set(by_name) == set(PRESENT) and all(r["problem"] is None for r in options["repos"])
    assert by_name[spec.name]["id"] == h.repo_id and by_name[spec.name]["goal"] == spec.goal
    assert by_name[spec.name]["noun_plural"] == spec.item_noun_plural
    assert options["bounds"]["repeats"] == [1, 3]

    # 2. pin: the commits, the grader files, K, the estimates and the headroom band from loop.json
    pin = h.wiring.pin({"repo": h.repo_id, "privacy": "off"})
    commits = [c["commit"] for c in pin["commits"]]
    assert pin["commit"] == head == commits[0] and pin["last_pin"] is None
    baseline = spec.baseline  # the tests loop says "initial": the loop repo's first commit
    if baseline == loops.BASELINE_INITIAL:
        baseline = git(paths[which], "rev-list", "--max-parents=0", "HEAD")
        assert which == "tests" and re.fullmatch(r"[0-9a-f]{40}", baseline)
    assert baseline in commits or len(commits) >= loop_wiring.MAX_COMMITS  # review L8: the list is capped
    grader = set(git(paths[which], "ls-tree", "-r", "--name-only", "HEAD", "--", "immutable").split("\n"))
    listed = {f["path"] for f in pin["files"]}
    assert listed == grader | {"loop.json"}, sorted(listed ^ (grader | {"loop.json"}))
    assert all(f["size"] > 0 for f in pin["files"] if not f["path"].endswith(".gitkeep"))
    assert pin["reruns"] == lr.K_RERUNS == 3
    per = lr.EVAL_ITEM_USD["haiku"]
    assert pin["estimates"] == {"propose": lr.PROPOSE_ESTIMATE_USD,
                                **{w: pytest.approx(per * spec.splits[s]) for w, s in
                                   (("practice", "train"), ("check", "dev"), ("unseen", "holdout"))}}
    assert pin["headroom"] == {"low": 0.3, "high": 0.7, "share": None, "state": None}
    assert pin["loop"]["splits"] == {"practice": spec.splits["train"], "check": spec.splits["dev"],
                                     "unseen": spec.splits["holdout"]}
    assert pin["loop"]["runs_candidate_code"] is spec.runs_candidate_code and pin["loop"]["models"]["eval"] == "haiku"

    # 3. prepare with R = 1, then with R = 2: the summary a user reads before Hello
    def body(r):
        return h.body(pin=head, iterations=ITERATIONS, best_of=1, cost_cap_usd=float(spec.budgets["cost_cap_usd"]),
                      plateau=3, repeats=r, models={"proposer": spec.proposer_model, "eval": spec.eval_model},
                      privacy="off")
    prepared_by_r = {r: h.wiring.prepare(body(r)) for r in (1, 2)}
    lines = {r: check_launch_summary(p, spec, r, head, ITERATIONS) for r, p in prepared_by_r.items()}
    assert f"Repository: {NAMES[which]} (id {h.repo_id})" in lines[1]
    assert [x for x in lines[1] if x not in lines[2]] != []  # R changes what is signed

    # 4. commit (the harness's test key, as Hello would sign) and drive the setup
    chosen = prepared_by_r[repeats]
    run_id = h.wiring.commit({"launch_id": chosen["launch_id"], "nonce": chosen["nonce"],
                              "signature": h.sign(chosen["launch_id"], chosen["nonce"], chosen["summary"])})["run_id"]
    run = h.run(run_id)
    assert run.runner.s["run"]["repeats"] == repeats
    first = h.wiring.detail({"run_id": run_id, "privacy": "off"})
    assert first["headroom"] is None  # not known before the check re-runs are scored
    assert first["gain"]["bar"] is None and first["gain"]["source"] is None and first["gain"]["reruns"] == 3
    plays = proposer([False, True])
    h.drive(run_id, propose=plays, until=lambda: run.runner.s["phase"] in ("iterating", "stopped"))
    assert run.runner.s["phase"] == "iterating", (run.runner.s["feed"][-3:], h.jobs.outputs[-1:])
    assert [(e["split"], e["repeat"], e["better"]) for e in steer.evals[:3]] == [
        ("train", 1, False), ("dev", lr.K_RERUNS, False), ("holdout", repeats, False)]
    pin_hash = run.runner.s["run"]["pin_hash"]
    assert run.runner.s["looks"][pin_hash] == {"train": 1, "dev": 1, "holdout": repeats}  # the K re-runs: one look
    assert len(run.runner.s["noise"]["dev_means"]) == lr.K_RERUNS
    start = run.runner._version(1)
    assert start["scores"] == {"train": 0.0, "dev": 0.0, "holdout": 0.0}  # the steered start version answers badly
    setup = h.wiring.detail({"run_id": run_id, "privacy": "off"})
    assert setup["headroom"] == {"share": 0.0, "low": 0.3, "high": 0.7, "state": "too_hard", "version": 1,
                                 "baseline": setup["headroom"]["baseline"], "direction": "max"}
    assert setup["gain"]["source"] == "first_estimate" and setup["gain"]["bar"] == pytest.approx(0.02)  # sd 0: the margin
    assert setup["looks"]["unseen"] == repeats

    if which in ("pipeline", "tests") and reference is None:
        pytest.skip(NO_REFERENCE if which == "pipeline" else NO_TESTS_REFERENCE)

    # 5. the tries: version 2 turned down (a reason a user can read), version 3 passes every gate
    h.drive(run_id, propose=plays)
    card = run.runner.pending_card()
    assert card is not None and card["version"] == 3, run.runner.s["feed"][-4:]
    noun = spec.item_noun_plural
    v2, v3 = run.runner._version(2), run.runner._version(3)
    assert v2["status"] == "turned_down" and v2["gate"]["gate"] == "check_score"
    assert v2["gate"]["reason"] == f"Not better than version 1 on check {noun}"
    feed = [f["text"] for f in run.runner.s["feed"]]
    assert f"Version 2 rejected by the rules: not better than version 1 on check {noun}" in feed, feed
    assert v2["scores"]["holdout"] is None  # never looked at the unseen items
    rejected = [e["data"] for e in events_of(h, "harness.rejected")]
    assert [(e["by"], e["gate"], e["version"]) for e in rejected] == [("gate", "check_score", 2)]
    gates = [g["gate"] for g in v3["lines"]]
    assert all(g["passed"] for g in v3["lines"])
    tail = ["hard_checks", "noise_floor", *(["paired"] if repeats > 1 else []), "item_check",
            "cost_quality"]  # 5.2 D5: the cost and quality rule (no slices declared: no slice guard)
    assert gates[:5] == ["scope", "tamper", "repeat", "budget", "rung"] and gates[-len(tail):] == tail
    assert gates.count("check_score") == 1 and ("paired" in gates) is (repeats > 1)
    assert [g["gate"] for g in card["gates"]] == gates
    parent_items, cand_items = start["holdout_items"], v3["holdout_items"]
    diffs = sorted(cand_items[k] - parent_items[k] for k in parent_items)
    if which == "pipeline":
        assert diffs == [0.0] * 3 + [1.0] * 5  # 5 of the 8 unseen tasks changed: the paired gate's fewest
    elif which == "tests":  # a reference suite kills every mutant (1.0), the stub none (0.0): 5 of 16 modules changed
        assert diffs == [0.0] * 11 + [1.0] * 5 and sorted(cand_items.values()) == [0.0] * 11 + [1.0] * 5
        assert v3["scores"]["dev"] == pytest.approx(1 / 8) and v3["scores"]["train"] == 0.0  # 1 check module
    else:
        assert all(d > 0 for d in diffs) and len(diffs) == 12
    judged = v3["judgement"]
    assert judged["label"] == "better" and judged["improvement"] == pytest.approx(statistics.fmean(diffs))
    assert judged["bar"] == card["bar"] and card["improvement"] == judged["improvement"]
    paired = loop_gates.gate_paired(parent_items, cand_items, noise_floor_passed=True, direction=spec.direction,
                               noun=spec.item_noun, noun_plural=noun)
    if repeats > 1:
        line = next(g for g in v3["lines"] if g["gate"] == "paired")
        assert line["reason"] == paired.reason and paired.passed
        if which == "pipeline":
            assert paired.numbers == {"mean_diff": pytest.approx(0.625), "better": 5, "worse": 0, "ties": 3,
                                      "changed": 5, "items": 8, "p": 1 / 32}
            assert paired.reason == ("Better on 5 of 5 changed tasks (chance alone would do this 3.1% of the time; 5% "
                                     "or less needed)")
        elif which == "tests":
            assert paired.numbers == {"mean_diff": pytest.approx(0.3125), "better": 5, "worse": 0, "ties": 11,
                                      "changed": 5, "items": 16, "p": 1 / 32}
            assert paired.reason == ("Better on 5 of 5 changed modules (chance alone would do this 3.1% of the time; "
                                     "5% or less needed)")
        else:
            assert paired.numbers["better"] == paired.numbers["changed"] == 12 and paired.numbers["p"] == 1 / 4096
    # the evals the tries made: practice and check once each, the unseen items R times for the one that got there
    tries = steer.evals[3:]
    assert [(e["split"], e["repeat"], e["better"]) for e in tries] == [
        ("train", 1, False), ("dev", 1, False), ("train", 1, True), ("dev", 1, True), ("holdout", repeats, True)]
    assert all(e["cli"] == str(CLI[0]) and e["fake"] == ("1", "c5b") for e in steer.evals)  # never a real claude
    assert all(code == 0 for code, _out, _err in h.jobs.outputs), h.jobs.outputs
    assert run.runner.s["looks"][pin_hash]["holdout"] == 2 * repeats and card["looks"] == 2 * repeats
    after = h.wiring.detail({"run_id": run_id, "privacy": "off"})
    assert after["gain"]["source"] == "judged" and after["gain"]["bar"] == card["bar"]

    # 6. promotion: the card waits; its Hello summary; one approval with the test key; the ref mirror and the state
    shown = h.wiring.detail({"run_id": run_id, "privacy": "off"})["card"]
    assert shown["id"] == card["id"] and shown["version"] == 3 and shown["diff"] is not None
    assert run.runner.s["active"] == 1 and _active_ref(h) is None  # nothing moved before the decision
    ready = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve", "privacy": "off"})
    card_lines = ready["summary"].split("\n")
    items = spec.splits["holdout"]
    assert card_lines[1] == "Active commit: none"  # 5.2 D3: the fixed lines first (the target, the record's active)
    assert card_lines[2] == f"Change: Version 3 beat version 1 on {items} unseen {noun} by more than the noise"
    assert "Decision: approve version 3" in card_lines
    assert (f"Evidence: {card['improvement']:+.3f} against version 1 on {items} unseen {noun}; it needed more than "
            f"+-{card['bar']:.3f} to count") in card_lines
    assert f"Unseen looks: the unseen {noun} have been scored {2 * repeats} times under this grader pin" in card_lines
    assert f"Commit: {v3['commit']}" in card_lines and f"Grader pin: {head}" in card_lines
    assert f"Repository: {NAMES[which]}" in card_lines
    assert all(0 < len(x) < 300 for x in card_lines)
    done = h.wiring.card_commit({"prepare_id": ready["prepare_id"], "nonce": ready["nonce"],
                                 "signature": h.card_sign(ready["prepare_id"], ready["nonce"], ready["summary"], ALICE)})
    assert done == {"ok": True, "run_id": run_id, "card_id": card["id"], "decision": "approve", "active_version": 3,
                    "ref_mirror": "ok"}
    assert _active_ref(h) is None and run.runner.s["active"] == 3  # 5.2 D3: an approval moves no ref
    saved = next(r for r in state_doc(h)["loops"]["runs"] if r["run_id"] == run_id)
    assert saved["runner"]["active"] == 3  # (5.2 D3: the run's own ref_mirror field is 5.1's; the answer says it)
    assert [e["data"]["version"] for e in events_of(h, "harness.accepted") if e["data"]["by"] == "user"] == [3]
    assert [e["data"]["status"] for e in events_of(h, "loop.card")] == ["pending", "approved"]
    h.drive(run_id, propose=plays, until=lambda: run.stopped())
    assert run.runner.s["stop_reason"] == "iterations" and h.wiring.active_children() == 0
    assert h.wiring.detail({"run_id": run_id, "privacy": "off"})["story"]["active"]["version"] == 3
    h.settle(run_id)
    h.go_live()  # 5.2 D3: going live is its own Hello step, once the run stopped
    assert _active_ref(h) == v3["commit"]
    # the loop's source was only read: its HEAD is the one cloned, and it has no mirror ref (the real repos are read
    # once, into the snapshots: see snapshot)
    snap = prepared["snaps"][which]
    assert _run_git(snap, ["rev-parse", "HEAD"], tmp_path) == prepared["heads"][which]
    for key, other in prepared["snaps"].items():  # review L4: every ref of every source is as it was before the module
        assert refs_of(other, tmp_path) == prepared["refs"][key]


JUMPY = frozenset({0, 1, 2, 3, 4, 6})  # every day but Saturday (its project block): copying last week lands mid-band


def test_a_start_version_inside_the_headroom_band_runs_on_with_no_warning(tmp_path, prepared):
    """Planner item 3 (C9): the inside-band path end to end. The calendar's start version copies last week (on a JUMPY
    calendar its pset hours swap each week, so it misses them), which scores inside the 30-70 % band on the check days
    (0.59 on this synthetic data): the detail's headroom state is "inside" (the loop page draws its warning only from a
    state other than that), the loop goes on to its tries, and a try that is no better is turned down."""
    cal = clone_at(prepared["snaps"]["calendar"], "main", tmp_path / "calendar")  # never the user's real days
    synth = load_synth(cal)
    split, _status, _staged = morning_split(cal, synthetic_calendar(synth, jumpy=JUMPY), synth, tmp_path)
    assert split.returncode == 0
    steer = Steer(tmp_path, None, bad_plan="copy")
    h = LH(tmp_path, loop_dir=cal, loop_name=NAMES["calendar"])
    h.jobs.on_spawn = steer
    spec = loops.parse_loop_spec((cal / "loop.json").read_bytes())
    head = h.head()
    ready = h.wiring.prepare(h.body(pin=head, iterations=1, best_of=1, cost_cap_usd=8.0, plateau=3, repeats=1,
                                    models={"proposer": spec.proposer_model, "eval": spec.eval_model}, privacy="off"))
    run_id = h.wiring.commit({"launch_id": ready["launch_id"], "nonce": ready["nonce"],
                              "signature": h.sign(ready["launch_id"], ready["nonce"], ready["summary"])})["run_id"]
    run = h.run(run_id)
    plays = proposer([False])
    h.drive(run_id, propose=plays, until=lambda: run.runner.s["phase"] in ("iterating", "stopped"))
    assert run.runner.s["phase"] == "iterating", run.runner.s["feed"][-3:]
    means = run.runner.s["noise"]["dev_means"]
    assert len(means) == lr.K_RERUNS
    share = statistics.fmean(means)
    assert 0.3 <= share <= 0.7, share  # the synthetic calendar keeps copy-last-week inside the band
    detail = h.wiring.detail({"run_id": run_id, "privacy": "off"})
    assert detail["headroom"] == {"share": pytest.approx(share), "low": 0.3, "high": 0.7, "state": "inside",
                                  "version": 1, "baseline": detail["headroom"]["baseline"], "direction": "max"}
    assert run.runner._version(1)["scores"]["dev"] == pytest.approx(share)
    assert detail["looks"]["unseen"] == 1
    h.drive(run_id, propose=plays, until=lambda: run.stopped())
    v2 = run.runner._version(2)
    assert v2["status"] == "turned_down" and v2["gate"]["gate"] == "check_score"  # the same answers: not better
    assert run.runner.s["stop_reason"] == "iterations" and run.runner.pending_card() is None
    assert all(e["fake"] == ("1", "c5b") and not e["better"] for e in steer.evals)  # never a real claude
    assert refs_of(prepared["snaps"]["calendar"], tmp_path) == prepared["refs"]["calendar"]


def _active_ref(h: LH) -> str | None:
    try:
        return git(h.loop, "rev-parse", "--verify", "--quiet", loop_wiring.ACTIVE_REF)
    except Exception:  # noqa: BLE001 - no such ref
        return None
