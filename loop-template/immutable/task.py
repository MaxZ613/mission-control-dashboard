"""The toy task (replace this file for a real loop): small arithmetic questions.

An item is `{"a": <int>, "b": <int>, "op": "add" | "sub" | "mul"}`. The model sees the harness and the question and must
answer with the number only. Per item: score 1 or 0, and pass when right. Metrics: `accuracy` (the primary) and
`error_cost` (the weighted error costs example, below). Slices: the accuracy per operation. Hard check:
`answers_are_numbers` (every answer is a whole number).

Weighted error costs (an example; 5.2 D4): some mistakes cost more than others. `costs.json`, beside this file, is a small
weight table, one cost per kind of mistake (`close`: off by one; `wrong`: any other number; `no_number`: not a number at
all). `error_cost` is the mean cost per item (0 when every answer is right; lower is better), reported beside the
primary. It is not a primary as it stands: the per-item scores stay accuracy (higher is better), and the dashboard reads
item scores in the loop's direction. A grader that makes a cost its primary (`"direction": "min"`) must score each item by
its cost too. The table is frozen with the grader: the writer can neither read nor change it.

Free ceiling checks (an example of the grader contract; 5.2 D4): `CEILING_CHECKS` are simple no-AI predictors scored
like a model's answers (`eval.py --ceiling NAME`). A loop lists the ones it wants in loop.json's `ceiling_checks`; the
dashboard runs them before any paid step and shows them next to the starting version's score.

Standard library only: this file runs from the grader export, outside the dashboard.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

OPS = {"add": lambda a, b: a + b, "sub": lambda a, b: a - b, "mul": lambda a, b: a * b}
NUMBER_RX = re.compile(r"\s*(-?\d{1,12})\s*")
MAX_ITEM_BYTES = 4096
COSTS_FILE = Path(__file__).resolve().parent / "costs.json"
MISTAKES = ("close", "wrong", "no_number")
# The free ceiling checks: no model, no cost. "add_only" is a rule-only answerer (it knows adding and says 0 otherwise);
# "first_number" copies the question's first number.
CEILING_CHECKS = {
    "add_only": lambda item: str(item["a"] + item["b"]) if item["op"] == "add" else "0",
    "first_number": lambda item: str(item["a"]),
}


class TaskError(ValueError):
    pass


def item_id(item: dict) -> str:
    """The item's sha256 over its canonical JSON (independent of the file's line endings or spacing)."""
    return hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def load_items(folder: Path) -> list[tuple[str, dict]]:
    """Every `*.json` item of a folder, sorted by file name, as (sha256, item)."""
    folder = Path(folder)
    if not folder.is_dir():
        raise TaskError("The items folder is missing.")
    out = []
    for path in sorted(folder.glob("*.json")):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_ITEM_BYTES:
            raise TaskError("An item is not a small regular file.")
        item = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(item, dict) or set(item) != {"a", "b", "op"} or item["op"] not in OPS \
                or any(type(item[k]) is not int or abs(item[k]) > 10**6 for k in ("a", "b")):
            raise TaskError("An item is not {a, b, op}.")
        out.append((item_id(item), item))
    if not out:
        raise TaskError("The items folder holds no items.")
    if len({key for key, _ in out}) != len(out):
        raise TaskError("Two items are the same.")
    return out


def prompt(context: str, item: dict) -> str:
    """The harness first, the question last (on its own line)."""
    return (f"{context}\n\nAnswer the question with the number only.\n"
            f"QUESTION: {item['a']} {item['op']} {item['b']}\n")


def parse_answer(text: str) -> int | None:
    match = NUMBER_RX.fullmatch(text)
    return int(match.group(1)) if match else None


def score(item: dict, answer: str) -> tuple[float, bool, int | None]:
    """(score, passed, the answer as a number or None)."""
    got = parse_answer(answer)
    ok = got is not None and got == OPS[item["op"]](item["a"], item["b"])
    return (1.0 if ok else 0.0), ok, got


def load_costs(path: Path = COSTS_FILE) -> dict[str, float]:
    """The weight table: exactly one cost (a number from 0 to 100) per kind of mistake."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or set(doc) != set(MISTAKES) or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100 for v in doc.values()):
        raise TaskError(f"costs.json is not one cost from 0 to 100 for each of {', '.join(MISTAKES)}.")
    return {k: float(v) for k, v in doc.items()}


def mistake(item: dict, got: int | None) -> str | None:
    """The kind of mistake an answer made (None: right)."""
    if got is None:
        return "no_number"
    right = OPS[item["op"]](item["a"], item["b"])
    if got == right:
        return None
    return "close" if abs(got - right) == 1 else "wrong"


def ceiling_answer(name: str, item: dict) -> str:
    """A free ceiling check's answer to one item (no model)."""
    if name not in CEILING_CHECKS:
        raise TaskError("That is not one of this task's free checks.")
    return CEILING_CHECKS[name](item)


def summarize(results: list[tuple[str, dict, float, bool, int | None]], costs: dict[str, float] | None = None) -> dict:
    """One run's metrics, items, checks and slices (the eval file's run object). With `costs` (the weight table) the
    metrics also hold `error_cost`, the mean weighted cost of the mistakes per item."""
    items = {key: {"score": s, "pass": ok} for key, _item, s, ok, _got in results}
    accuracy = sum(s for _k, _i, s, _ok, _g in results) / len(results)
    slices = {}
    for op in OPS:
        scores = [s for _k, item, s, _ok, _g in results if item["op"] == op]
        if scores:
            slices[op] = sum(scores) / len(scores)
    checks = {"answers_are_numbers": all(got is not None for *_rest, got in results)}
    metrics = {"accuracy": accuracy}
    if costs is not None:
        kinds = [mistake(item, got) for _k, item, _s, _ok, got in results]
        metrics["error_cost"] = sum(costs[k] for k in kinds if k is not None) / len(results)
    return {"metrics": metrics, "items": items, "checks": checks, "slices": slices}


def failures(results: list[tuple[str, dict, float, bool, int | None]]) -> list[dict]:
    """Practice-item failures for the proposer: the question, the right answer and the model's number (if any)."""
    return [{"item": key, "question": f"{item['a']} {item['op']} {item['b']}",
             "expected": OPS[item["op"]](item["a"], item["b"]), "got": got}
            for key, item, _s, ok, got in results if not ok]
