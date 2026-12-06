"""Stage 4 B7: the cost-rate rule. A launched run whose cost over the last WINDOW_S extrapolates above a threshold per hour.

Pure, in stuck.py's style: a function of the usage the view already prices (source timestamps and estimated costs) and the
launched runs that have not ended, evaluated at `now`. It raises a `cost` alert through the A4 machinery (alerts.cost_alert:
one id per launch, so a run that stays above the line is one toast) and never stops the run (user answer U4).

The rate is the cost of the run's usage in (now - WINDOW_S, now], times 3600 / WINDOW_S: the window is always the full ten
minutes, so a run's first expensive minute is not extrapolated from one request. A run's subagents (their runs name it as
parent) count with it: they spend under the same launch. Unpriced usage (cost None) adds nothing: the rule never guesses.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

WINDOW_S = 600.0
PER_HOUR = 3600.0 / WINDOW_S


@dataclass(frozen=True)
class CostItem:
    run_id: str
    launched_at: str  # the launch's source ts (the alert id anchors on it)
    rate_per_hour: float


def rates(usage: Iterable[tuple[float, str, float | None]], owner: Mapping[str, str], now: float) -> dict[str, float]:
    """{launched run id: $/h} from usage rows (epoch seconds, run id, cost). `owner` maps a run id (the launched run and
    each of its subagents) to the launched run it spends for."""
    spent: dict[str, float] = {}
    lo = now - WINDOW_S
    for ts, run_id, cost in usage:
        root = owner.get(run_id)
        if root is None or cost is None or not lo < ts <= now:
            continue
        spent[root] = spent.get(root, 0.0) + cost
    return {run_id: total * PER_HOUR for run_id, total in spent.items()}


def over(usage, owner: Mapping[str, str], launched: Mapping[str, str], now: float, threshold: float) -> list[CostItem]:
    """The launched runs (run id -> launch ts; only those still running) whose rate is ABOVE `threshold` $/h."""
    found = rates(usage, owner, now)
    out = [CostItem(run_id, launched[run_id], round(rate, 4)) for run_id, rate in found.items()
           if run_id in launched and rate > threshold]
    out.sort(key=lambda item: (-item.rate_per_hour, item.run_id))
    return out
