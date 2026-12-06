"""5.2 D3 test support: a fixture loop that can run a shadow test (docs/briefs/s5-2-d3-states.md).

The toy loop tools/new_loop.py makes, with two changes committed on top, both inside the test's own temporary copy:
loop.json gains `"shadow": {"items": N, "batches": K}`, and immutable/eval.py becomes a small wrapper. For the loop's own
splits the wrapper runs the toy loop's eval unchanged (moved, byte for byte, to immutable/eval_base.py); for
`--split shadow --batch B` it writes a synthetic eval file: one item per fresh day, each scored from the version's own
harness/ (each `rule:` line adds SHADOW_STEP, times SHADOW_SIGN from the environment) plus a fixed per-item jitter, so a
version with more rules scores higher (or lower, with MC_SHADOW_SIGN=-1). No model is called and nothing costs money; the
eval file names a cost (MC_SHADOW_COST, default 0.01) so the cap can be tested.

No real loop repo is read: the toy loop is the dashboard's own template, copied under the test's tmp_path.
"""
from __future__ import annotations

import json
from pathlib import Path

WRAPPER = r'''
import hashlib, json, os, runpy, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


if arg("--split") != "shadow":
    sys.argv[0] = str(HERE / "eval_base.py")
    runpy.run_path(str(HERE / "eval_base.py"), run_name="__main__")
    raise SystemExit(0)

spec = json.loads((HERE.parent / "loop.json").read_text(encoding="utf-8"))
items, batch = int(spec["shadow"]["items"]), int(arg("--batch"))
if os.environ.get("MC_SHADOW_CRASH") == "1":
    raise SystemExit(3)
rules = 0
for path in sorted(Path(arg("--harness")).rglob("*")):
    if path.is_file():
        rules += sum(1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                     if line.startswith("rule:"))
sign = float(os.environ.get("MC_SHADOW_SIGN", "1"))
step = float(os.environ.get("MC_SHADOW_STEP", "0.05"))
out = {}
for i in range(items):
    key = hashlib.sha256(f"shadow:{batch}:{i}".encode()).hexdigest()
    jitter = int(key[:4], 16) / 65535 * 0.1
    score = 0.5 + jitter + sign * step * rules
    out[key] = {"score": round(score, 6), "pass": score >= 0.5}
mean = sum(v["score"] for v in out.values()) / len(out)
doc = {"format": 1, "split": "shadow", "cost_usd": float(os.environ.get("MC_SHADOW_COST", "0.01")),
       "model_calls": items, "runs": [{"metrics": {spec["primary"]: mean}, "items": out, "checks": {}, "slices": {}}]}
Path(arg("--out")).write_text(json.dumps(doc), encoding="utf-8")
'''


def shadow_harness(tmp_path: Path, *, items: int = 40, batches: int = 3, days: int | str | None = "all",
                   margin: float | None = None, **kw):
    """A C5b harness (loop_wiring_harness.LH) over the toy loop with the shadow changes committed on top."""
    from loop_wiring_harness import LH, commit, from_template
    from tools import new_loop
    loop = tmp_path / "loop"
    from_template(loop, "loop", lambda target, _env: new_loop.new_loop(target))
    commit(loop, add_shadow(loop, items, batches, days=days, margin=margin), "shadow fixture")
    return LH(tmp_path, **kw)


def manifest(days: int) -> str:
    """5.2 D3q: the frozen grader's fresh-day count, as the calendar grader's immutable/shadow/manifest.json has it."""
    return json.dumps({"format": 1, "days": days}) + "\n"


def add_shadow(loop: Path, items: int = 40, batches: int = 3, *, days: int | str | None = "all",
               margin: float | None = None) -> dict:
    """The files to commit on the toy loop at `loop` (a test's own copy) so it can run a shadow test. 5.2 D3q: the
    shadow folder's manifest counts `days` fresh days ("all": items x batches, every batch scorable; None: no shadow
    folder at all; any other text: the manifest's own text), and the shadow block carries `margin` when one is given."""
    spec = json.loads((loop / "loop.json").read_text(encoding="utf-8"))
    spec["shadow"] = {"items": items, "batches": batches, **({} if margin is None else {"margin": margin})}
    base = (loop / "immutable" / "eval.py").read_bytes()
    files = {"loop.json": json.dumps(spec, indent=2) + "\n", "immutable/eval_base.py": base,
             "immutable/eval.py": WRAPPER.lstrip()}
    if isinstance(days, str) and days != "all":  # a manifest's text as given (a malformed one)
        files["immutable/shadow/manifest.json"] = days
    elif days is not None:
        files["immutable/shadow/manifest.json"] = manifest(items * batches if days == "all" else int(days))
    return files
