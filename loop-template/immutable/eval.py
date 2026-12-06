"""The loop's eval runner (frozen with the grader; plan §5).

    python -I eval.py --harness <dir> --split train|dev|holdout --out <file> [--repeat k] [--data <dir>] [--cli <path>]
                      [--ceiling NAME]

`--ceiling NAME` (5.2 D4) scores one of the task's free ceiling checks (task.CEILING_CHECKS: no model, no cost) on the
check items instead of the model: one run, `model_calls` 0 and `cost_usd` 0, so the dashboard can show how far a simple
predictor gets before any paid step. The weight table `costs.json` (weighted error costs) is read on every run.

Runs every item of the split through the model (3 at a time) with the candidate's harness as context, `k` times
(--repeat, 1 to 5: the noise floor's dev re-runs), and writes ONE JSON file with numbers and names only:

    {"format": 1, "split": "dev", "runs": [{"metrics": {...}, "items": {"<sha256>": {"score": 1.0, "pass": true}},
     "checks": {...}, "slices": {...}}], "cost_usd": 0.0012, "model_calls": 12, "artifact": "out.failures.json"}

`artifact` (practice items only) names a file next to the output with the failed questions, for the proposer. Unseen
(holdout) items come from immutable/holdout/ in the export; practice and check items from <data>/train and <data>/dev
(default: the `data/` folder beside the harness). Any failure exits 2 and leaves no output file (the runner counts it a
crash). Nothing printed ever holds a model's answer.

Standard library only: this file runs from the grader export, outside the dashboard.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # (python -I leaves the script's folder off sys.path; only the export's own files load)

import model_call  # noqa: E402
import task  # noqa: E402

PARALLEL = 3  # plan §5.2: eval items run 3 at a time (the PC's process-start stalls)
MAX_REPEAT = 5


def read_loop() -> dict:
    doc = json.loads((HERE.parent / "loop.json").read_text(encoding="utf-8"))
    return {"primary": doc["primary"], "model": doc["models"]["eval"]}


def items_folder(split: str, harness: Path, data: Path | None) -> Path:
    if split == "holdout":
        return HERE / "holdout"
    return (data or harness.parent / "data") / split


def run_once(items, context: str, model: str, ledger: model_call.Ledger, timeout: float, cli: str | None = None,
             harness: Path | None = None):
    def one(entry):
        key, item = entry
        answer = model_call.call(task.prompt(context, item), model=model, ledger=ledger, timeout=timeout,
                                 cli=cli, harness=harness)
        return (key, item, *task.score(item, answer))
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        return list(pool.map(one, items))


def run_ceiling(items, name: str):
    """One run of a free ceiling check: each item answered by the task's own predictor (no model call)."""
    return [(key, item, *task.score(item, task.ceiling_answer(name, item))) for key, item in items]


def write_atomic(path: Path, doc) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Score a harness on one split.")
    parser.add_argument("--harness", required=True, type=Path)
    parser.add_argument("--split", required=True, choices=("train", "dev", "holdout"))
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--data", type=Path, default=None)
    parser.add_argument("--timeout", type=float, default=model_call.DEFAULT_TIMEOUT_S)
    parser.add_argument("--cli", default=None, help="absolute path of the Claude CLI (the runner passes it)")
    parser.add_argument("--ceiling", default=None, help="score this free ceiling check (no model) on the check items")
    args = parser.parse_args(argv)
    out: Path = args.out
    artifact = out.with_name(out.stem + ".failures.json")
    try:
        if not 1 <= args.repeat <= MAX_REPEAT:
            raise task.TaskError(f"--repeat is not a number from 1 to {MAX_REPEAT}.")
        if args.ceiling is not None and (args.split != "dev" or args.repeat != 1):
            raise task.TaskError("A free check runs once, on the check items.")
        if not args.harness.is_dir():
            raise task.TaskError("The harness folder is missing.")
        model_call.check_cwd(os.getcwd(), args.harness)  # review L1: run from a separate working folder
        loop = read_loop()
        items = task.load_items(items_folder(args.split, args.harness, args.data))
        costs = task.load_costs()
        ledger = model_call.Ledger()
        runs, failed = [], []
        if args.ceiling is not None:  # a free check: no context, no model
            runs.append(task.summarize(run_ceiling(items, args.ceiling), costs))
        else:
            context = model_call.build_context(args.harness)
            for _ in range(args.repeat):
                results = run_once(items, context, loop["model"], ledger, args.timeout, args.cli, args.harness)
                runs.append(task.summarize(results, costs))
                failed = task.failures(results)
        doc = {"format": 1, "split": args.split, "runs": runs, "cost_usd": round(ledger.total_cost_usd, 6),
               "model_calls": ledger.calls}
        if loop["primary"] not in runs[0]["metrics"]:
            raise task.TaskError("The task does not report the loop's primary metric.")
        if args.split == "train":  # failure details for the proposer: practice items only, never check or unseen
            write_atomic(artifact, {"failures": failed})
            doc["artifact"] = artifact.name
        write_atomic(out, doc)
    except (model_call.ModelCallError, task.TaskError, ValueError, OSError, KeyError, TypeError) as exc:
        for leftover in (out, artifact, out.with_name(out.name + ".tmp"), artifact.with_name(artifact.name + ".tmp")):
            try:
                leftover.unlink()
            except OSError:
                pass
        own = isinstance(exc, (model_call.ModelCallError, task.TaskError))  # our own plain messages quote no input
        print(f"eval failed: {exc if own else type(exc).__name__}", file=sys.stderr)
        return 2
    print(f"eval: {args.split}, {len(items)} items x {args.repeat} run(s), {ledger.calls} model calls, "
          f"${ledger.total_cost_usd:.4f} at list price")
    return 0


if __name__ == "__main__":
    sys.exit(main())
