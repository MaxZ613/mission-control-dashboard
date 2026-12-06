"""Stage 3 A4: the alert projection. Which status changes raise an alert, and the stable ids.

Pure: it reads the status rows the live board and the attention list are derived from (projections.StatusTracker), and
keeps no state of its own. Everything is a function of the event log's source timestamps, never of when this code runs:

  * An alert is raised when a run ENTERS waiting_approval, waiting_input or failed. "Enters" is a change of status in the
    run's observed history (RunStatus.transitions, derived from observations ordered by source ts), so a run that sits in
    a waiting state is one entry, however often it is observed or read, and a new `waiting_for` within the same waiting
    status is not a new entry.
  * A run's open alert is its LATEST entry, and alert_id is a UUIDv5 of (run_id, that entry's source ts, its kind). It
    depends on nothing older: the tracker keeps only the newest observations of a run (projections.MAX_OBSERVATIONS), and
    store pruning drops old events, so anything computed over a run's whole history (an earlier design folded entries by
    a cool-down counted from the oldest one) changes when that history is trimmed. A restart, a reconnect or a rebuild of
    the view from seq 0 (a wipe, a prune, a `rewrite_gen` bump, the timer) derives the same latest entry, so the same id:
    the frontend, which remembers the ids it has handled, never shows an old alert again.
  * Only OPEN alerts are served: the run is in an attention state now (the same rule as projections.needs_attention, so
    the badge, the attention list and the alerts agree). Stale rows (A3b) are ignored, and unverified hook claims never
    reach the tracker at all (A5: StatusTracker._one drops them), so neither raises anything.

What is NOT here, and why (docs/briefs/s3-a4-report.md, Decisions): the per-run cool-down (a re-entry less than 2 minutes
of SOURCE time after the run's last raised alert is no new toast), grouping several alerts into one toast, the start-up
summary and the "already handled" set. The cool-down needs a memory of the alerts already raised that a trimmed history
cannot give; the others depend on when the app received an alert, whether its window is focused and the privacy level at
the moment a toast is shown. Those live, persisted, in frontend/src/alerts/scheduler.ts.

Alerts carry no content: a fixed kind, the run id, a source timestamp, and the project as the attention answer masks it
(core/agents/api.py builds the served shape). Stage 4a fills `actions` (approve / deny) on the same objects.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from . import projections as pj

ALERT_KINDS = {"waiting_approval": "approval", "waiting_input": "input", "failed": "failed"}
KIND_ORDER = ("approval", "input", "failed")
ALERT_NAMESPACE = uuid.UUID("6f0c2b4e-8a51-5d3e-9c47-a4a1e7d2b913")  # fixed forever: changing it re-raises every alert
MAX_ALERTS = 500  # an answer carries at most this many open alerts (oldest first), like the attention list's bound


@dataclass(frozen=True)
class Alert:
    alert_id: str
    run_id: str
    kind: str  # "approval" | "input" | "failed"
    raised_at: str  # the source ts of the entry that raised it


def alert_id(run_id: str, raised_at: str, kind: str) -> str:
    return str(uuid.uuid5(ALERT_NAMESPACE, f"{run_id}\0{raised_at}\0{kind}"))


def _parse(ts: str) -> float:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()


def current_reason(row: pj.RunStatus, now: datetime, failed_window_s: float = pj.FAILED_WINDOW_S) -> str | None:
    """The attention reason of a row now, by projections.needs_attention's rule (waiting first, then a recent failure)."""
    if row.status in pj.ATTENTION_STATUSES:
        return row.status
    if row.outcome == "fail" and now.timestamp() - _parse(row.since) <= failed_window_s:
        return None if row.failure_seen else "failed"  # 5.3 E2b item 5: Seen on this failure (projections.apply_marks)
    return None


def entries(row: pj.RunStatus) -> list[tuple[str, str]]:
    """The run's entries into an alert state, oldest first, as (source ts, kind). Waiting states come from the observed
    transitions (a change of status; a new `waiting_for` within one waiting status is the same entry); a failure is the
    last `ended` transition when the run's outcome is `fail` (earlier ends had an outcome the row no longer holds), or the
    row's own `since` when the end is its only knowledge of the run."""
    out: list[tuple[str, str]] = []
    carried = row.entered_before  # the status before the retained window, if older observations were trimmed
    previous: str | None = None
    for n, (ts, status, _waiting) in enumerate(row.transitions):
        # a window that starts in the status the trimmed history ended in continues it: the entry is the trimmed one's
        entered = carried[1] if n == 0 and carried and status == carried[0] else ts
        if status in pj.ATTENTION_STATUSES and (status != previous or entered != ts):
            out.append((entered, ALERT_KINDS[status]))
        previous = status
    if row.outcome == "fail":
        out.append((pj.failure_at(row), "failed"))  # 5.3 E2b: one rule with the Seen mark (projections.failure_at)
    out.sort(key=lambda e: e[0])
    return out


def open_alerts(rows: Mapping[str, pj.RunStatus], now: datetime) -> list[Alert]:
    """The open alert of every run that needs the user now: its latest entry, with the kind it is in now. Oldest first."""
    out: list[Alert] = []
    for run_id, row in rows.items():
        if row.stale:
            continue  # A3b: a stale row never raises (today only idle/unknown rows can be stale; this holds if that changes)
        reason = current_reason(row, now)
        if reason is None:
            continue
        kind = ALERT_KINDS[reason]
        # the latest entry of the kind the run is in NOW (review 2, R1: a failed run that was resumed and then asked for
        # approval is still "failed" by the attention rule, and its failure entry, not the approval, raised the alert)
        found = [ts for ts, entry_kind in entries(row) if entry_kind == kind]
        if not found:
            continue
        ts = found[-1]
        out.append(Alert(alert_id(run_id, ts, kind), run_id, kind, ts))
    out.sort(key=lambda a: (a.raised_at, a.run_id))
    return out  # b9b S1: uncut here (it cut the OLDEST MAX_ALERTS); api.attention cuts, waiting kinds and newest first


# --- B4: two more kinds through the same machinery (ids, the served shape, the frontend's scheduler) -----------------------
# "finished": a run's turn is the user's (core/agents/your_turn.py); "stuck": a run may be stuck (core/agents/stuck.py). The
# id is a pure function of the run and the source ts its item anchors on (and, for stuck, the rule), so a restart, a
# reconnect or a rebuild never raises it again, and a NEW turn end (or a new streak) is a new alert.
B4_KINDS = ("finished", "stuck")
KIND_ORDER = KIND_ORDER + B4_KINDS


def finished_alert(run_id: str, ended_at: str) -> Alert:
    return Alert(alert_id(run_id, ended_at, "finished"), run_id, "finished", ended_at)


def stuck_alert(run_id: str, rule: str, since: str) -> Alert:
    return Alert(alert_id(run_id, since, f"stuck:{rule}"), run_id, "stuck", since)


# --- B7: the cost-rate alert of a launched run (core/agents/cost_rate.py) ----------------------------------------------------
# One id per launch (anchored on the launch's source ts): a run that stays above the threshold is one toast, and a restart
# or a rebuild never raises it again. A resumed launch is a new launch, so it may raise its own.
B7_KINDS = ("cost",)
KIND_ORDER = KIND_ORDER + B7_KINDS


def cost_alert(run_id: str, launched_at: str) -> Alert:
    return Alert(alert_id(run_id, launched_at, "cost"), run_id, "cost", launched_at)
