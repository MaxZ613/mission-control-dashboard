"""5.2 D6 test support: a fixture loop whose eval file reports its data's export (docs/briefs/s5-2-d6-hygiene.md).

The toy loop tools/new_loop.py makes, with immutable/eval.py turned into a small wrapper committed on top, inside the
test's own temporary copy (the shadow and D5 fixtures' pattern). The wrapper runs the toy loop's eval unchanged (moved,
byte for byte, to immutable/eval_base.py), then, when MC_D6_VERSION is set in its environment, adds the grader
contract's `dataset` block (core/agents/loops.py) to the file it wrote:

- `version`: MC_D6_VERSION (the tests set content-like canaries, so a leak of the string is caught by a plain search);
- `reason`, `moved_from_unseen`, `new_items`, `to_shadow`: from MC_D6_REASON, MC_D6_MOVED, MC_D6_NEW and MC_D6_SHADOW,
  each only when set (a count not set is "not reported").

The tests change these between evals through the wiring's `child_env_extra` (what a re-export by the split script would
change). No model is called and nothing costs money; no real loop repo is read.
"""
from __future__ import annotations

import json
from pathlib import Path

# content-like dataset version strings (plan §11): none may reach the lineage, the state file or any view
CANARY_V1 = "canary_dentist_tuesday_v1"
CANARY_V2 = "canary_salary_review_v2"
CANARY_V3 = "canary_family_dinner_v3"
CANARIES = (CANARY_V1, CANARY_V2, CANARY_V3)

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
version = os.environ.get("MC_D6_VERSION")
if version:
    out = Path(arg("--out"))
    doc = json.loads(out.read_text(encoding="utf-8"))
    block = {"version": version}
    if os.environ.get("MC_D6_REASON"):
        block["reason"] = os.environ["MC_D6_REASON"]
    for key, env in (("moved_from_unseen", "MC_D6_MOVED"), ("new_items", "MC_D6_NEW"), ("to_shadow", "MC_D6_SHADOW")):
        if os.environ.get(env):
            block[key] = int(os.environ[env])
    doc["dataset"] = block
    out.write_text(json.dumps(doc), encoding="utf-8")
'''

D6_ENV = ("MC_D6_VERSION", "MC_D6_REASON", "MC_D6_MOVED", "MC_D6_NEW", "MC_D6_SHADOW")


def d6_harness(tmp_path: Path, *, look_limits: dict | None = None, shadow: dict | None = None, **kw):
    """A C5b harness (loop_wiring_harness.LH) over the toy loop with the D6 wrapper committed on top (and, when given,
    loop.json's `look_limits` and `shadow` block: the spec only, no shadow eval is run)."""
    from loop_wiring_harness import LH, commit, from_template
    from tools import new_loop
    loop = tmp_path / "loop"
    from_template(loop, "loop", lambda target, _env: new_loop.new_loop(target))
    commit(loop, d6_files(loop, look_limits, shadow), "d6 fixture")
    return LH(tmp_path, **kw)


def d6_files(loop: Path, look_limits: dict | None = None, shadow: dict | None = None) -> dict:
    """The files to commit on the toy loop at `loop` (a test's own copy) so its eval can report a dataset version."""
    files = {"immutable/eval_base.py": (loop / "immutable" / "eval.py").read_bytes(),
             "immutable/eval.py": WRAPPER.lstrip()}
    if look_limits is not None or shadow is not None:
        spec = json.loads((loop / "loop.json").read_text(encoding="utf-8"))
        if look_limits is not None:
            spec["look_limits"] = dict(look_limits)
        if shadow is not None:
            spec["shadow"] = dict(shadow)
        files["loop.json"] = json.dumps(spec, indent=2) + "\n"
    return files


def set_dataset(h, version: str | None, **counts) -> None:
    """What the next evals report: `version` (None: no dataset block) and the counts given (reason, moved, new,
    shadow); every other D6 switch is cleared."""
    env = h.wiring.child_env_extra
    for key in D6_ENV:
        env.pop(key, None)
    if version is not None:
        env["MC_D6_VERSION"] = version
    names = {"reason": "MC_D6_REASON", "moved": "MC_D6_MOVED", "new": "MC_D6_NEW", "shadow": "MC_D6_SHADOW"}
    for key, value in counts.items():
        env[names[key]] = str(value)
