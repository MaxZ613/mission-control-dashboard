"""Stage 5.2 SN and FO: snoozed rows and focus mode, the one store and the one set of rules.

What it holds (run ids and times only: never a title, a project, a prompt or any content):
  * snoozes: ((run id, snoozed at, until), ...), oldest first, at most MAX_SNOOZES. A row on the Agents page is snoozed
    for 15 min or 1 h (SNOOZE_MINUTES);
  * focus: (since, until) while focus mode is on (until None: "until I turn it off"), else None (FOCUS_MINUTES);
  * hold_all: "hold everything" (focus then holds the needs-you chime and toasts too). A setting: it stays when focus ends.

Where it lives: its own small file next to the agents settings file, agents-quiet.json, written by the collector only
(the same atomic, hardened, checked-private writer as the hide marks: agents_settings._write) through its signed
`POST /settings` route, and read by server.py once per refresh with the rest of the agents settings
(agents_settings.load puts it on AgentsSettings.quiet). Never dashboard-settings.json: that file is the user's own.
A collector from before SN never opens it; a broken, oversized or non-private file means nothing is snoozed and focus is
off: never an error.

The rules, in one place (the app's buttons and, later, the desk's command tool CM both go through `apply_change`):
  * a snooze is IN FORCE while its time is not up AND the row has not risen since: the row's current anchor (the source
    time of what put it on its list: an alert's raised_at, a turn's end, a stuck streak's start) is at or before the
    snooze's mark. A new approval, a new turn end or a new failure is a newer anchor, so it wakes the row at once.
    The mark is the collector's clock or the row's own newest activity, whichever is later (so a snooze takes even when
    a source clock ran a little ahead), exactly like the hide marks;
  * a snooze names a run the collector holds a row for (else "unknown run"); a second snooze of a run replaces its first;
  * focus is on from `since` until `until` (or until turned off);
  * every write first drops what has run out (snoozes whose time is up, or whose run the collector no longer holds, and
    a focus whose time is up), then keeps the newest MAX_SNOOZES: the store stays small without a timer.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import schema, winsec

QUIET_FILE = "agents-quiet.json"
QUIET_VERSION = 1
MAX_SNOOZES = 200
QUIET_MAX_BYTES = 32 * 1024  # MAX_SNOOZES entries are about 19 KiB
SNOOZE_MINUTES = (15, 60)
FOCUS_MINUTES = (30, 60, None)  # None: until it is turned off
MAX_SPAN_S = 60 * 60 + 60  # the longest snooze or timed focus (1 h), plus a minute of slack (a mark after `now`)
OUTCOMES = ("done", "nothing")


class QuietError(ValueError):
    """A change the rules refuse. The message names the rule, never a value."""


class ShapeError(QuietError):
    """Not one of the change shapes (the route answers 400 "invalid request")."""


class UnknownRun(QuietError):
    """A snooze of a run the collector holds no row for (the route answers 400 "unknown run")."""


@dataclass(frozen=True)
class QuietState:
    snoozes: tuple = ()  # ((run id, snoozed at, until), ...), oldest first
    focus: tuple | None = None  # (since, until | None) while on
    hold_all: bool = False


EMPTY = QuietState()


def to_ts(moment: datetime) -> str:
    """The store's time format (core/agents/store.to_ts), so a mark compares with source times as text."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_ts(value) -> datetime | None:
    """A real UTC time in the store's format, or None."""
    if not (isinstance(value, str) and schema.TS_RX.fullmatch(value)):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _run_id(value) -> bool:
    return isinstance(value, str) and schema.UUID_RX.fullmatch(value) is not None


# --- the change shapes (the route's body; CM's commands map onto the same four) -------------------------------------------
#   {"snooze": "<run id>", "minutes": 15 | 60}         snooze one row
#   {"wake": "<run id>"}                               undo a snooze (the Snoozed fold's "Wake now")
#   {"focus": "on", "minutes": 30 | 60 | null}         focus mode on (null: until it is turned off)
#   {"focus": "off"}                                   focus mode off
#   {"focus_hold_all": true | false}                   "hold everything" (a setting; it stays when focus ends)
SHAPES = (frozenset({"snooze", "minutes"}), frozenset({"wake"}), frozenset({"focus", "minutes"}), frozenset({"focus"}),
          frozenset({"focus_hold_all"}))


def is_quiet_change(body) -> bool:
    """The body has the keys of one of the shapes (its values are checked by normalize)."""
    return isinstance(body, dict) and frozenset(body) in SHAPES


def _minutes(value, allowed) -> bool:
    """`value` is one of `allowed`, by type too (True is not 1, 15.0 is not 15)."""
    return any(value is None if a is None else (type(value) is int and value == a) for a in allowed)


def normalize(body) -> dict | None:
    """The change as the collector takes it, or None when it is not one of the shapes (strict: no other key, no other
    value). server.py checks the shape with this before it forwards anything."""
    if not is_quiet_change(body):
        return None
    keys = frozenset(body)
    if keys == {"snooze", "minutes"}:
        ok = _run_id(body["snooze"]) and _minutes(body["minutes"], SNOOZE_MINUTES)
        return {"snooze": body["snooze"], "minutes": body["minutes"]} if ok else None
    if keys == {"wake"}:
        return {"wake": body["wake"]} if _run_id(body["wake"]) else None
    if keys == {"focus", "minutes"}:
        ok = body["focus"] == "on" and _minutes(body["minutes"], FOCUS_MINUTES)
        return {"focus": "on", "minutes": body["minutes"]} if ok else None
    if keys == {"focus"}:
        return {"focus": "off"} if body["focus"] == "off" else None
    return {"focus_hold_all": body["focus_hold_all"]} if type(body["focus_hold_all"]) is bool else None


# --- the rules ------------------------------------------------------------------------------------------------------------
def pruned(state: QuietState, now: datetime, known: Callable[[str], bool] | None = None) -> QuietState:
    """The state without what has run out: snoozes whose time is up (or, with `known`, whose run is no longer held) and a
    focus whose time is up; then the newest MAX_SNOOZES."""
    stamp = to_ts(now)
    kept = tuple(s for s in state.snoozes if s[2] > stamp and (known is None or known(s[0])))[-MAX_SNOOZES:]
    focus = state.focus if focus_now(state, now) is not None else None
    return replace(state, snoozes=kept, focus=focus)


def apply_change(state: QuietState, body, now: datetime,
                 anchor_of: Callable[[str], str | None]) -> tuple[QuietState, str]:
    """THE rules function: one change (a shape above) applied to `state` at `now` -> (the new state, "done" | "nothing").
    `anchor_of(run_id)`: the newest source time of the run's row the collector holds (its newest activity), or None when
    it holds no row for it. The app's route calls this; the desk's command route (CM) calls it too, so there is one copy.
    Raises ShapeError for a body that is not a shape, UnknownRun for a snooze of a run with no row."""
    change = normalize(body)
    if change is None:
        raise ShapeError("not a quiet change")
    base = pruned(state, now, lambda run_id: anchor_of(run_id) is not None)
    if "snooze" in change:
        run_id = change["snooze"]
        anchor = anchor_of(run_id)
        if anchor is None:
            raise UnknownRun("no row for that run")
        at = max(to_ts(now), anchor if parse_ts(anchor) is not None else "")
        until = to_ts(now + timedelta(minutes=change["minutes"]))
        snoozes = tuple(s for s in base.snoozes if s[0] != run_id) + ((run_id, at, until),)
        return replace(base, snoozes=snoozes[-MAX_SNOOZES:]), "done"
    if "wake" in change:
        left = tuple(s for s in base.snoozes if s[0] != change["wake"])
        return replace(base, snoozes=left), "done" if len(left) != len(base.snoozes) else "nothing"
    if "focus_hold_all" in change:
        same = base.hold_all is change["focus_hold_all"]
        return replace(base, hold_all=change["focus_hold_all"]), "nothing" if same else "done"
    if change["focus"] == "off":
        return replace(base, focus=None), "nothing" if base.focus is None else "done"
    minutes = change["minutes"]
    until = None if minutes is None else to_ts(now + timedelta(minutes=minutes))
    # turned on again while on (the desk's `focus 30`): the same period, a new end; its start stays, so the app's count
    # of what was held carries on and no summary appears in the middle
    since = base.focus[0] if base.focus is not None else to_ts(now)
    return replace(base, focus=(since, until)), "done"


def anchor_from_rows(rows: Mapping) -> Callable[[str], str | None]:
    """The `anchor_of` for apply_change from the tracker's rows (run id -> row): a row's newest source time is the later
    of its last activity and its start; None for a run with no row. One copy for the collector, the demo and CM."""
    def anchor_of(run_id: str) -> str | None:
        row = rows.get(run_id)
        return None if row is None else max(row.last_active or "", row.since or "")
    return anchor_of


def snoozed_now(state: QuietState, anchors: Mapping[str, str], now: datetime) -> dict[str, tuple[str, str]]:
    """The snoozes in force now: run id -> (snoozed at, until). `anchors`: run id -> the source time of what put the row
    on its list now (a run on no list has none: its snooze is in force until its time is up)."""
    stamp = to_ts(now)
    out: dict[str, tuple[str, str]] = {}
    for run_id, at, until in state.snoozes:
        if until > stamp and anchors.get(run_id, "") <= at:
            out[run_id] = (at, until)
    return out


def woken_now(state: QuietState, anchors: Mapping[str, str], now: datetime) -> list[str]:
    """The rows woken by TIME: a snooze whose time is up, the row on a list now (it has an anchor) and not risen since
    its mark (else it was woken by the rise, which the app toasts and chimes as usual). The app chimes once for a row
    that moves from its snoozed list to this one. A snooze undone ("Wake now") is no longer in the store, so it is never
    here. Expired snoozes stay in the store until the next write, which is enough for the app to see the move."""
    stamp = to_ts(now)
    return [run_id for run_id, at, until in state.snoozes
            if until <= stamp and run_id in anchors and anchors[run_id] <= at]


def split(state: QuietState, entries, now: datetime) -> tuple[dict, list, dict]:
    """5.3 E2b item 6: the ONE snooze split both answers use (api.quiet_split for the attention answer, status_route.judge
    for the status answer, so the desk and outside displays agree with the app). `entries`: (run id, source ts, level or
    None) for each thing that puts a row on a list now (an attention item's since: "needs", a stuck row's since: "needs",
    a Your turn row's end: "turn", an alert's raised_at: None). A row's anchor is the newest of its entries' times.
    Returns (held: run id -> (snoozed at, until), the snoozes in force (snoozed_now); woke: the run ids woken by time and
    back on a list (woken_now); levels: run id -> its first level)."""
    anchors: dict[str, str] = {}
    levels: dict[str, str] = {}
    for run_id, ts, level in entries:
        if isinstance(run_id, str) and isinstance(ts, str):
            anchors[run_id] = max(anchors.get(run_id, ""), ts)
        if level is not None and isinstance(run_id, str):
            levels.setdefault(run_id, level)
    held = snoozed_now(state, anchors, now) if state.snoozes else {}
    woke = woken_now(state, {r: anchors.get(r, "") for r in levels}, now) if state.snoozes else []
    return held, woke, levels


def focus_now(state: QuietState, now: datetime) -> tuple[str, str | None] | None:
    """(since, until | None) while focus is on at `now`, else None."""
    if state.focus is None:
        return None
    since, until = state.focus
    return (since, until) if until is None or until > to_ts(now) else None


# --- the file -------------------------------------------------------------------------------------------------------------
def quiet_path(settings_path: Path) -> Path:
    return Path(settings_path).with_name(QUIET_FILE)


def _span_ok(start: str, end: str) -> bool:
    a, b = parse_ts(start), parse_ts(end)
    return a is not None and b is not None and -MAX_SPAN_S <= (b - a).total_seconds() <= MAX_SPAN_S


def _valid(doc) -> QuietState:
    """A quiet document -> its state: each snooze checked on its own (a bad one is dropped, not the file), one per run (the
    last wins), the newest MAX_SNOOZES; a focus that is not two times (or a time and null) is off; hold_all only for a
    literal true. A span longer than MAX_SPAN_S (a planted file) is dropped."""
    raw = doc.get("snoozes")
    kept: dict[str, tuple[str, str, str]] = {}
    if isinstance(raw, list):
        for entry in raw[-(4 * MAX_SNOOZES):]:
            if isinstance(entry, list) and len(entry) == 3 and _run_id(entry[0]) and _span_ok(entry[1], entry[2]):
                kept.pop(entry[0], None)
                kept[entry[0]] = (entry[0], entry[1], entry[2])
    focus = doc.get("focus")
    focus_ok = isinstance(focus, list) and len(focus) == 2 and parse_ts(focus[0]) is not None \
        and (focus[1] is None or _span_ok(focus[0], focus[1]))
    return QuietState(tuple(kept.values())[-MAX_SNOOZES:], (focus[0], focus[1]) if focus_ok else None,
                      doc.get("hold_all") is True)


def to_bytes(state: QuietState) -> bytes:
    doc = {"version": QUIET_VERSION, "snoozes": [list(s) for s in state.snoozes],
           "focus": list(state.focus) if state.focus is not None else None, "hold_all": state.hold_all is True}
    return json.dumps(doc, separators=(",", ":")).encode("utf-8")


def _reject_constant(_name):
    raise ValueError("non-finite number")


def load(path: Path | None, *, check=None) -> QuietState:
    """The quiet state, or EMPTY for a missing, oversized, unreadable, non-private or malformed file. Never raises."""
    if path is None:
        return EMPTY
    try:
        if not os.path.isfile(path) or os.path.islink(path) or os.path.getsize(path) > QUIET_MAX_BYTES:
            return EMPTY
        (check or winsec.check_private)(path)
        with open(path, "rb") as handle:
            doc = json.loads(handle.read(QUIET_MAX_BYTES + 1).decode("utf-8"), parse_constant=_reject_constant)
    except (OSError, ValueError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
        return EMPTY
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc.get("version") != QUIET_VERSION:
        return EMPTY
    return _valid(doc)


def save(path: Path, state: QuietState, *, harden=None, check=None) -> None:
    """Atomic, hardened, checked private (agents_settings._write). The collector is the only caller. Raises OSError /
    winsec errors (the route answers 500)."""
    from .agents_settings import _write  # (here: agents_settings imports this module)
    _write(Path(path), to_bytes(_valid(json.loads(to_bytes(state)))), harden=harden, check=check)


# --- what the attention answer serves (core/agents/api.py) ----------------------------------------------------------------
def served_focus(state: QuietState, now: datetime) -> dict | None:
    """{"since", "until"} while focus is on, else None. Times only."""
    on = focus_now(state, now)
    return None if on is None else {"since": on[0], "until": on[1]}
