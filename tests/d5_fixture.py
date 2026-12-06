"""5.2 D5 test support: a fixture loop with declared slices (docs/briefs/s5-2-d5-gates-ab.md).

The toy loop tools/new_loop.py makes, with two changes committed on top, both inside the test's own temporary copy (the
shadow fixture's pattern, tests/shadow_fixture.py): loop.json gains `"slices": SLICES` (three canary names that read
like private calendar content, so a leak of any of them is caught by a plain text search), and immutable/eval.py becomes
a small wrapper. The wrapper runs the toy loop's eval unchanged (moved, byte for byte, to
immutable/eval_base.py), then rewrites only the slices and the cost of the file it wrote:

- each run's slices become slices 1 and 3 (the run's primary score) and slice 2 (0.8), plus the two names of
  UNDECLARED, which the loop does not declare (the reader drops and counts them: "2 undeclared slices ignored");
- the planted bug: a version whose harness/ holds a `rule: <MC_D5_HURT_RULE>` line (default `div`) scores 0 on slice 2
  on the unseen items, so it is better overall and worse on one slice (the slice guard turns it down);
- each run's `slice_items` gives every declared slice 6 items (the grader contract: counts are required with declared
  slices); MC_D5_SMALL=1 puts slice 2 under the floor (too small to judge), MC_D5_NOCOUNT=1 sends no counts;
- the cost is a fixed $MC_D5_COST a run (default 0.01), so the cost and quality rule compares like with like.

No model is called and nothing costs money. No real loop repo is read: the toy loop is the dashboard's own template,
copied under the test's tmp_path.
"""
from __future__ import annotations

import json
from pathlib import Path

# canaries (review): content-like names, none of which may reach the lineage, or any view at semi or full
SLICES = ["canary_dentist_visits", "canary_salary_review", "canary_family_dinners"]
UNDECLARED = ["canary_therapy_notes", "canary_lawyer_calls"]
CANARIES = tuple(SLICES + UNDECLARED)

WRAPPER = r'''
import json, os, runpy, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


sys.argv[0] = str(HERE / "eval_base.py")
try:
    runpy.run_path(str(HERE / "eval_base.py"), run_name="__main__")
except SystemExit as exc:
    if exc.code not in (None, 0):
        raise
out = Path(arg("--out"))
doc = json.loads(out.read_text(encoding="utf-8"))
spec = json.loads((HERE.parent / "loop.json").read_text(encoding="utf-8"))
rules = set()
for path in sorted(Path(arg("--harness")).rglob("*")):
    if path.is_file():
        rules |= {line[5:].strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                  if line.startswith("rule:")}
hurt = os.environ.get("MC_D5_HURT_RULE", "div") in rules and doc["split"] == "holdout"
for run in doc["runs"]:
    primary = run["metrics"][spec["primary"]]
    run["slices"] = {S1: primary, S2: 0.0 if hurt else 0.8, S3: primary, U1: 0.5, U2: 0.5}
    if os.environ.get("MC_D5_NOCOUNT") != "1":
        run["slice_items"] = {S1: 6, S2: 2 if os.environ.get("MC_D5_SMALL") == "1" else 6, S3: 6}
doc["cost_usd"] = float(os.environ.get("MC_D5_COST", "0.01")) * len(doc["runs"])
out.write_text(json.dumps(doc), encoding="utf-8")
'''


def d5_harness(tmp_path: Path, *, slices: list | None = None, **kw):
    """A C5b harness (loop_wiring_harness.LH) over the toy loop with the D5 changes committed on top."""
    from loop_wiring_harness import LH, commit, from_template
    from tools import new_loop
    loop = tmp_path / "loop"
    from_template(loop, "loop", lambda target, _env: new_loop.new_loop(target))
    commit(loop, add_slices(loop, SLICES if slices is None else slices), "d5 fixture")
    return LH(tmp_path, **kw)


def add_slices(loop: Path, slices: list) -> dict:
    """The files to commit on the toy loop at `loop` (a test's own copy) so it reports and declares slices."""
    spec = json.loads((loop / "loop.json").read_text(encoding="utf-8"))
    spec["slices"] = list(slices)
    base = (loop / "immutable" / "eval.py").read_bytes()
    names = "".join(f"{k} = {v!r}\n" for k, v in zip(("S1", "S2", "S3", "U1", "U2"), CANARIES))
    return {"loop.json": json.dumps(spec, indent=2) + "\n", "immutable/eval_base.py": base,
            "immutable/eval.py": WRAPPER.lstrip().replace("HERE = Path", names + "HERE = Path", 1)}
