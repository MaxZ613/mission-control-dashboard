"""Stage 3 A3b: the agents settings file, owned by the collector (project labels and the titles opt-in).

    %LOCALAPPDATA%\\MissionControl\\agents\\agents-settings.json
    {"version": 1, "labels": {"h:<16 hex>": "<label text>", ...}, "titles": false, "hidden": ["h:<16 hex>", ...]}
    B4 keeps its "seen" marks in their OWN file next to it, agents-seen.json (fix round L4: a collector from before B4
    refuses a settings file with an unknown key, so the settings file never gets one; see the B4 block at the end).
    CS keeps the "Show side sessions in Your turn" switch in that seen file too, for the same reason (the CS block).

A3c: `hidden` lists the project hashes the user hid from Settings -> Projects (at most MAX_HIDDEN, no repeats). It changes
only that list: nothing in the store or on the Agents page. A file without it (A3b's) means nothing is hidden. A wipe that
resets the salt clears it with the labels (without_names).

Who writes it: ONLY the collector, through its signed `POST /settings` route (Tauri -> server.py, signed -> collector,
signed; every answer verified, exactly like the wipe). The write is atomic (a hardened temp file in the same private folder,
then os.replace) and the result is checked private.
Who reads it: the collector (at start and after each write: the titles switch) and server.py, once per refresh (like A6's
billing.json), to apply the labels at read time. server.py never writes it.

A label's text is constrained to the text of the schema's own `l:` label pattern (letters, digits, space, `_ . -`, 1-40
characters), so it can never hold a path, an address or a control character. At most MAX_LABELS labels. A missing, broken,
oversized or non-private file means NO labels and titles OFF: never an error page, never a partly applied file.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import secrets
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import quiet as quiet_mod, schema, winsec

SETTINGS_FILE = "agents-settings.json"
SETTINGS_VERSION = 1
MAX_LABELS = 500
MAX_BYTES = 64 * 1024
LABEL_TEXT_RX = re.compile(r"[A-Za-z0-9 _.-]{1,40}")  # fullmatch: exactly the text of schema.HASH_RX's "l:" branch
PROJECT_HASH_RX = re.compile(r"h:[0-9a-f]{16}")  # fullmatch: a salted project hash, the only key a label may have
MAX_HIDDEN = 500  # A3c
KEYS = frozenset({"version", "labels", "titles", "hidden"})
LOAD_STATS: Counter = Counter()  # loads by outcome: defaults, file, invalid (numbers only)


class SettingsError(ValueError):
    """An invalid settings document or change. The message names the rule, never the value."""


@dataclass(frozen=True)
class AgentsSettings:
    labels: Mapping = field(default_factory=dict)  # project hash -> label text
    titles: bool = False  # the titles opt-in: OFF by default
    status: str = "defaults"  # "defaults" (no file) | "file" | "invalid" (a bad file: the defaults are used)
    hidden: frozenset = frozenset()  # A3c: project hashes hidden from the Settings list (nothing else changes)
    seen: tuple = ()  # B4: ((run id, the turn end it was marked seen at), ...), oldest first, at most MAX_SEEN (own file)
    side_sessions: bool = False  # CS: "Show side sessions in Your turn": OFF by default (kept in the seen file, see below)
    hidden_runs: tuple = ()  # HR: ((run id, the time it was hidden), ...), oldest first, at most MAX_HIDDEN_RUNS (own file)
    quiet: quiet_mod.QuietState = quiet_mod.EMPTY  # 5.2 SN/FO: snoozes and focus mode (core/agents/quiet.py, own file)
    # 5.3 E2b item 7: Mark finished: ((run id, the time marked), ...), oldest first, at most MAX_HIDDEN_RUNS (own file,
    # the hide marks' format; the rule: projections.finished_mark_holds)
    finished_runs: tuple = ()

    def label_for(self, project_hash) -> str | None:
        return self.labels.get(project_hash) if isinstance(project_hash, str) else None

    def is_hidden(self, project_hash) -> bool:
        return isinstance(project_hash, str) and project_hash in self.hidden

    def seen_map(self) -> dict[str, str]:
        """B4: run id -> the turn end the user marked seen."""
        return dict(self.seen)


DEFAULTS = AgentsSettings()


def clean_label(text) -> str | None:
    """The label as stored: surrounding spaces stripped; None unless it fully matches LABEL_TEXT_RX and has a non-space
    character (so "l:" + it always matches schema.HASH_RX)."""
    if not isinstance(text, str) or len(text) > 200:
        return None
    text = text.strip()
    if not text or not LABEL_TEXT_RX.fullmatch(text):
        return None
    return text  # LABEL_TEXT_RX is exactly the "l:" branch of schema.HASH_RX (a test pins it)


def valid_project_hash(value) -> bool:
    return isinstance(value, str) and PROJECT_HASH_RX.fullmatch(value) is not None


def validate(doc) -> AgentsSettings:
    """A settings document -> AgentsSettings. Strict: an unknown key, a bad hash, a bad label, too many labels or a
    non-boolean titles value rejects the whole document (SettingsError)."""
    if not isinstance(doc, dict) or set(doc) - KEYS:
        raise SettingsError("not a settings document")
    version = doc.get("version", SETTINGS_VERSION)
    if type(version) is not int or version != SETTINGS_VERSION:  # `true == 1` in Python: the type is checked first
        raise SettingsError("unknown version")
    labels = doc.get("labels", {})
    titles = doc.get("titles", False)
    if not isinstance(labels, dict) or len(labels) > MAX_LABELS:
        raise SettingsError("labels: not a bounded object")
    if type(titles) is not bool:
        raise SettingsError("titles: not a boolean")
    hidden = doc.get("hidden", [])
    if not isinstance(hidden, list) or len(hidden) > MAX_HIDDEN:
        raise SettingsError("hidden: not a bounded list")
    if not all(valid_project_hash(h) for h in hidden) or len(set(hidden)) != len(hidden):
        raise SettingsError("hidden: an entry is not a project hash, or repeats")
    out = {}
    for key, text in labels.items():
        clean = clean_label(text)
        if not valid_project_hash(key) or clean is None or clean != text:
            raise SettingsError("labels: a key or a label fails its pattern")
        out[key] = clean
    return AgentsSettings(out, titles, "file", frozenset(hidden))


def to_doc(settings: AgentsSettings) -> dict:
    doc = {"version": SETTINGS_VERSION, "labels": dict(sorted(settings.labels.items())), "titles": bool(settings.titles),
           "hidden": sorted(settings.hidden)}
    return doc


def settings_path(env: Mapping | None = None) -> Path | None:
    base = (os.environ if env is None else env).get("LOCALAPPDATA")
    return Path(base) / "MissionControl" / "agents" / SETTINGS_FILE if base else None


def _reject_constant(_name):
    raise ValueError("non-finite number")


def load(path: Path | None, *, check=None) -> AgentsSettings:
    """The settings file, or the defaults (no labels, titles off), with B4's seen marks from their own file next to it.
    Never raises. `check` (winsec.check_private by default) must pass for each file: a file anyone else could have
    written is not trusted."""
    settings = _load_settings(path, check=check)
    if path is None:
        return settings
    seen, side = load_seen_file(Path(path).with_name(SEEN_FILE), check=check)
    settings = AgentsSettings(dict(settings.labels), settings.titles, settings.status, settings.hidden, seen, side) \
        if seen or side else settings
    quiet = quiet_mod.load(quiet_mod.quiet_path(path), check=check)  # 5.2 SN/FO: written only by the quiet route
    if quiet != quiet_mod.EMPTY:
        settings = dataclasses.replace(settings, quiet=quiet)
    finished = load_hidden_runs(Path(path).with_name(FINISHED_RUNS_FILE), check=check)  # 5.3 E2b item 7 (same format)
    if finished:
        settings = dataclasses.replace(settings, finished_runs=finished)
    hidden_runs = load_hidden_runs(Path(path).with_name(HIDDEN_RUNS_FILE), check=check)  # HR
    return dataclasses.replace(settings, hidden_runs=hidden_runs) if hidden_runs else settings


def _load_settings(path: Path | None, *, check=None) -> AgentsSettings:
    if path is None:
        LOAD_STATS["defaults"] += 1
        return DEFAULTS
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        LOAD_STATS["defaults"] += 1
        return DEFAULTS
    except OSError:
        LOAD_STATS["invalid"] += 1
        return AgentsSettings(status="invalid")
    try:
        if not os.path.isfile(path) or os.path.islink(path) or st.st_size > MAX_BYTES:
            raise SettingsError("not a small regular file")
        (check or winsec.check_private)(path)
        with open(path, "rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise SettingsError("too big")
        settings = validate(json.loads(raw.decode("utf-8"), parse_constant=_reject_constant))
    except (OSError, ValueError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
        LOAD_STATS["invalid"] += 1
        return AgentsSettings(status="invalid")
    LOAD_STATS["file"] += 1
    return settings


REPLACE_TRIES = 5  # fix round 3: os.replace on Windows fails while a reader (server.py, once a second) has the file open
REPLACE_WAIT_S = 0.05


def _replace(temp: Path, path: Path) -> None:
    """os.replace, tried again (REPLACE_TRIES in all, REPLACE_WAIT_S apart) on a PermissionError: a reader holding the
    target open for a moment. Any other error, or the last PermissionError, is raised."""
    for attempt in range(REPLACE_TRIES):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == REPLACE_TRIES - 1:
                raise
            time.sleep(REPLACE_WAIT_S)


def save(path: Path, settings: AgentsSettings, *, harden=None, check=None) -> None:
    """Write atomically: a new file next to the target (exclusive create, hardened, flushed), then os.replace, then the
    result is checked private. The collector is the only caller. Raises OSError / winsec errors (the route answers 500)."""
    path = Path(path)
    doc = to_doc(validate(to_doc(settings)))  # never write what the reader would refuse
    _write(path, json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8"), harden=harden, check=check)
    seen_path = path.with_name(SEEN_FILE)
    if settings.seen or settings.side_sessions or os.path.lexists(seen_path):  # B4: no file until the first mark (CS:
        _write(seen_path, seen_bytes(settings.seen, settings.side_sessions), harden=harden, check=check)  # or the switch)
    hidden_path = path.with_name(HIDDEN_RUNS_FILE)  # HR: no file until the first hide (an empty one after the last undo)
    if settings.hidden_runs or os.path.lexists(hidden_path):
        _write(hidden_path, hidden_runs_bytes(settings.hidden_runs), harden=harden, check=check)
    finished_path = path.with_name(FINISHED_RUNS_FILE)  # 5.3 E2b item 7: no file until the first Mark finished
    if settings.finished_runs or os.path.lexists(finished_path):
        _write(finished_path, hidden_runs_bytes(settings.finished_runs), harden=harden, check=check)


def _write(path: Path, data: bytes, *, harden=None, check=None) -> None:
    temp = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        (harden or winsec.harden_file)(temp)
        _replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    (check or winsec.check_private)(path)


def with_label(settings: AgentsSettings, project_hash, text) -> AgentsSettings:
    """A copy with one label set (text) or cleared (None). SettingsError for a bad hash or label, or one label too many."""
    if not valid_project_hash(project_hash):
        raise SettingsError("project_hash: not a project hash")
    labels = dict(settings.labels)
    if text is None:
        labels.pop(project_hash, None)
    else:
        clean = clean_label(text)
        if clean is None:
            raise SettingsError("label: letters, digits, spaces and _ . - only, 1 to 40 characters")
        if project_hash not in labels and len(labels) >= MAX_LABELS:
            raise SettingsError("labels: too many")
        labels[project_hash] = clean
    return AgentsSettings(labels, settings.titles, "file", settings.hidden, settings.seen, settings.side_sessions)


def with_titles(settings: AgentsSettings, on: bool) -> AgentsSettings:
    if type(on) is not bool:
        raise SettingsError("titles: not a boolean")
    return AgentsSettings(dict(settings.labels), on, "file", settings.hidden, settings.seen, settings.side_sessions)


class ShapeError(SettingsError):
    """A change request that is not one of the shapes (as opposed to a well-shaped change whose label is refused)."""


class HiddenLimit(SettingsError):
    """A3c: one hidden project more than MAX_HIDDEN."""


def with_hidden(settings: AgentsSettings, project_hash, hide) -> AgentsSettings:
    """A3c: a copy with one project hidden (True) or shown again (False); hiding a hidden one or showing a shown one
    changes nothing. ShapeError for a bad hash or a non-boolean; HiddenLimit for one hidden project too many."""
    if not valid_project_hash(project_hash) or type(hide) is not bool:
        raise ShapeError("not a hide change")
    hidden = set(settings.hidden)
    if hide:
        if project_hash not in hidden and len(hidden) >= MAX_HIDDEN:
            raise HiddenLimit("hidden: too many")
        hidden.add(project_hash)
    else:
        hidden.discard(project_hash)
    return AgentsSettings(dict(settings.labels), settings.titles, "file", frozenset(hidden), settings.seen,
                          settings.side_sessions)


def without_names(settings: AgentsSettings) -> AgentsSettings:
    """A salt reset (A3b review R3, A3c): every label and every hidden hash names a hash no run will have again, and the
    labels are the user's text: both go. The titles opt-in stays, and so do the seen marks (B4: run ids are not salted),
    and so does the side-sessions switch (CS)."""
    return AgentsSettings({}, settings.titles, "file", frozenset(), settings.seen, settings.side_sessions)


# --- B4: "seen" marks for the "your turn" list (core/agents/your_turn.py) ------------------------------------------------------
# One mark per run: the source ts of the turn end the user marked seen. A run whose latest end is at or before its mark is
# left out of the list, so it comes back when its NEXT turn ends. Bounded: a new mark beyond MAX_SEEN drops the oldest
# mark (the run it named is long past the 6 h stale rule by then). A mark can't name an end in the future (more than
# SEEN_FUTURE_S ahead of the collector's clock), so a forged mark can't hide a run's later turns.
#
# The marks live in their own file, agents-seen.json, next to the settings file: {"version": 1, "seen": [[run, ts], ...]}.
# Written by the same collector-only, atomic, hardened, checked-private writer (save); read by load. A collector from
# before B4 never opens it, so a rollback keeps its labels, hidden projects and titles (fix round L4). A bad entry in the
# file is dropped on its own (L3), a broken or non-private file means no marks: never an error, never the settings lost.
SEEN_FILE = "agents-seen.json"
SEEN_VERSION = 1
MAX_SEEN = 500
SEEN_FUTURE_S = 60.0  # fix round L5: source times come from this machine's clock (hooks, transcripts, the registry)
SEEN_MAX_BYTES = 64 * 1024  # MAX_SEEN marks are about 40 KiB


def _parse_ts(value) -> "datetime | None":
    """A real UTC time in the store's format, or None (TS_RX alone lets 2026-13-45T99:99:99.000Z through: L3)."""
    from datetime import datetime, timezone
    if not (isinstance(value, str) and schema.TS_RX.fullmatch(value)):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _valid_seen(raw) -> tuple:
    """The marks of a seen document: each entry checked on its own (a bad one is dropped, not the file), one per run
    (the last wins), the newest MAX_SEEN."""
    if not isinstance(raw, list):
        return ()
    marks: dict[str, str] = {}
    for mark in raw[-(4 * MAX_SEEN):]:
        if isinstance(mark, list) and len(mark) == 2 and isinstance(mark[0], str) \
                and schema.UUID_RX.fullmatch(mark[0]) and _parse_ts(mark[1]) is not None:
            marks.pop(mark[0], None)
            marks[mark[0]] = mark[1]
    return tuple(marks.items())[-MAX_SEEN:]


def seen_bytes(seen, side_sessions: bool = False) -> bytes:
    doc: dict = {"version": SEEN_VERSION, "seen": [list(mark) for mark in seen]}
    if side_sessions is True:  # CS: written only while on (a file without it, B4's, means off)
        doc["side_sessions"] = True
    return json.dumps(doc, separators=(",", ":")).encode("utf-8")


def load_seen_file(path: Path, *, check=None) -> tuple[tuple, bool]:
    """(the seen marks, the CS side-sessions switch), or ((), False) for a missing, oversized, unreadable, non-private or
    malformed file. The switch is on only for a literal `true`. Never raises."""
    try:
        if not os.path.isfile(path) or os.path.islink(path) or os.path.getsize(path) > SEEN_MAX_BYTES:
            return (), False
        (check or winsec.check_private)(path)
        with open(path, "rb") as handle:
            doc = json.loads(handle.read(SEEN_MAX_BYTES + 1).decode("utf-8"), parse_constant=_reject_constant)
    except (OSError, ValueError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
        return (), False
    if not isinstance(doc, dict) or doc.get("version") != SEEN_VERSION or type(doc.get("version")) is not int:
        return (), False
    return _valid_seen(doc.get("seen")), doc.get("side_sessions") is True


def load_seen(path: Path, *, check=None) -> tuple:
    """The seen marks, or () for a missing, oversized, unreadable, non-private or malformed file. Never raises."""
    return load_seen_file(path, check=check)[0]


# --- CS (stage 5.1): "Show side sessions in Your turn" ------------------------------------------------------------------------
# One boolean, OFF by default: off, a side session whose parent session is live is left out of "Your turn" and its toasts
# (core/agents/your_turn.py); on, it is listed as before CS. It lives in the seen file (both are "Your turn" state), never
# in the settings file: a collector from before CS refuses a settings file with an unknown key (fix round L4's reason), while
# its load_seen ignores an unknown key, so a rollback keeps every label (its next seen write drops the switch: back to off).
def with_side_sessions(settings: AgentsSettings, on) -> AgentsSettings:
    if type(on) is not bool:
        raise ShapeError("side_sessions: not a boolean")
    return AgentsSettings(dict(settings.labels), settings.titles, "file", settings.hidden, settings.seen, on)


def with_seen(settings: AgentsSettings, run_id, turn_ended_at, now=None) -> AgentsSettings:
    """A copy with `run_id` marked seen at `turn_ended_at` (the newest mark; the oldest one goes past MAX_SEEN). ShapeError
    for a value that is not a run id, not a time, or a time in the future."""
    from datetime import datetime, timezone  # (local: the module needs no clock otherwise)
    marked = _parse_ts(turn_ended_at)
    if not (isinstance(run_id, str) and schema.UUID_RX.fullmatch(run_id)) or marked is None:
        raise ShapeError("not a seen change")  # (L3: an impossible date is a 400, never a 500)
    now = now or datetime.now(timezone.utc)
    if (marked - now).total_seconds() > SEEN_FUTURE_S:
        raise ShapeError("seen: a time in the future")
    marks = [mark for mark in settings.seen if mark[0] != run_id] + [(run_id, turn_ended_at)]
    return AgentsSettings(dict(settings.labels), settings.titles, "file", settings.hidden, tuple(marks[-MAX_SEEN:]),
                          settings.side_sessions)


def apply_change(settings: AgentsSettings, body, now=None) -> AgentsSettings:
    """One settings change (see _apply_one), the HR hide marks carried over unchanged (they change only through
    with_hidden_run / without_hidden_run, which need the collector's live runs: core/agents/collector.py)."""
    new = _apply_one(settings, body, now)
    if new.finished_runs != settings.finished_runs:  # 5.3 E2b item 7: only through with_finished_run (the collector)
        new = dataclasses.replace(new, finished_runs=settings.finished_runs)
    if new.quiet != settings.quiet:  # 5.2 SN/FO: snoozes and focus change only through core/agents/quiet.py's rules
        new = dataclasses.replace(new, quiet=settings.quiet)
    return dataclasses.replace(new, hidden_runs=settings.hidden_runs) if new.hidden_runs != settings.hidden_runs else new


def _apply_one(settings: AgentsSettings, body, now=None) -> AgentsSettings:
    """One change request, exactly one of
        {"titles": true | false}                                     the titles opt-in
        {"project_hash": "h:<16 hex>", "label": "<text>" | null}     set or clear one project's label
        {"project_hash": "h:<16 hex>", "hidden": true | false}       A3c: hide or show one project in the Settings list
        {"run_id": "<uuid>", "turn_ended_at": "<ts>"}                B4: mark a run's turn end seen (`now`: the clock)
        {"side_sessions": true | false}                              CS: show side sessions in "Your turn"
    applied to a copy. ShapeError for any other shape; SettingsError for a refused hash or label; HiddenLimit for too many
    hidden projects."""
    if isinstance(body, dict) and set(body) == {"run_id", "turn_ended_at"}:  # B4
        return with_seen(settings, body["run_id"], body["turn_ended_at"], now)
    if isinstance(body, dict) and set(body) == {"side_sessions"}:  # CS
        return with_side_sessions(settings, body["side_sessions"])
    if isinstance(body, dict) and set(body) == {"titles"} and type(body["titles"]) is bool:
        return with_titles(settings, body["titles"])
    if isinstance(body, dict) and set(body) == {"project_hash", "label"} \
            and (body["label"] is None or isinstance(body["label"], str)):
        return with_label(settings, body["project_hash"], body["label"])
    if isinstance(body, dict) and set(body) == {"project_hash", "hidden"}:
        return with_hidden(settings, body["project_hash"], body["hidden"])
    raise ShapeError("not a settings change")

# --- HR (stage 5.1): "Hide this run" marks ----------------------------------------------------------------------------------
# One mark per run: the time it was hidden (a source-format ts: the collector's clock, or the run's own newest activity when
# that is later). The rule that reads them is core/agents/hidden_runs.py: a run (with every run under it) is left off the
# board, the counts, the toasts, Your turn and the stuck list while nothing in it happened after its mark, so any newer
# activity or observation brings it back at once, and a restart derives the same answer. Bounded: a new mark beyond
# MAX_HIDDEN_RUNS drops the oldest. Nothing in the store changes, ever.
#
# The marks live in their own file, agents-hidden-runs.json, next to the settings file: {"version": 1, "runs": [[run, ts],
# ...]}. Written by the same collector-only, atomic, hardened, checked-private writer (save, only once a mark was made);
# read by load. A collector from before HR never opens it (a rollback keeps every label), a bad entry is dropped on its own,
# and a broken or non-private file means no marks: never an error, never the settings lost. The wipe clears them.
HIDDEN_RUNS_FILE = "agents-hidden-runs.json"
HIDDEN_RUNS_VERSION = 1
MAX_HIDDEN_RUNS = 200
HIDDEN_RUNS_MAX_BYTES = 32 * 1024  # MAX_HIDDEN_RUNS marks are about 15 KiB


def _valid_hidden_runs(raw) -> tuple:
    """The marks of a hidden-runs document: each entry checked on its own (a bad one is dropped), one per run (the last
    wins), the newest MAX_HIDDEN_RUNS."""
    if not isinstance(raw, list):
        return ()
    kept: dict[str, str] = {}
    for entry in raw[-(4 * MAX_HIDDEN_RUNS):]:
        shaped = isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], str)
        if shaped and schema.UUID_RX.fullmatch(entry[0]) and _parse_ts(entry[1]) is not None:
            kept.pop(entry[0], None)  # (a repeat moves to the newest place)
            kept[entry[0]] = entry[1]
    return tuple(kept.items())[-MAX_HIDDEN_RUNS:]


def hidden_runs_bytes(marks) -> bytes:
    doc = {"version": HIDDEN_RUNS_VERSION, "runs": [list(mark) for mark in marks]}
    return json.dumps(doc, separators=(",", ":")).encode("utf-8")


def load_hidden_runs(path: Path, *, check=None) -> tuple:
    """The hide marks, or () for a missing, oversized, unreadable, non-private or malformed file. Never raises."""
    try:
        if not os.path.isfile(path) or os.path.islink(path) or os.path.getsize(path) > HIDDEN_RUNS_MAX_BYTES:
            return ()
        (check or winsec.check_private)(path)
        with open(path, "rb") as handle:
            doc = json.loads(handle.read(HIDDEN_RUNS_MAX_BYTES + 1).decode("utf-8"), parse_constant=_reject_constant)
    except (OSError, ValueError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
        return ()
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc.get("version") != HIDDEN_RUNS_VERSION:
        return ()
    return _valid_hidden_runs(doc.get("runs"))


def is_hide_change(body) -> bool:
    """HR: the shape {"run_id": ..., "hidden": ...} (its values are checked by with_hidden_run / without_hidden_run)."""
    return isinstance(body, dict) and set(body) == {"run_id", "hidden"}


def with_hidden_run(settings: AgentsSettings, run_id, hidden_at) -> AgentsSettings:
    """A copy with `run_id` hidden at `hidden_at` (the newest mark; the oldest one goes past MAX_HIDDEN_RUNS). ShapeError
    for a value that is not a run id or not a time. The caller (the collector) checks that the run is live."""
    if not (isinstance(run_id, str) and schema.UUID_RX.fullmatch(run_id)) or _parse_ts(hidden_at) is None:
        raise ShapeError("not a hide change")
    marks = [mark for mark in settings.hidden_runs if mark[0] != run_id] + [(run_id, hidden_at)]
    return dataclasses.replace(settings, status="file", hidden_runs=tuple(marks[-MAX_HIDDEN_RUNS:]))


def without_hidden_run(settings: AgentsSettings, run_id) -> AgentsSettings:
    """"Show again": a copy without `run_id`'s mark. ShapeError for a value that is not a run id."""
    if not (isinstance(run_id, str) and schema.UUID_RX.fullmatch(run_id)):
        raise ShapeError("not a hide change")
    return dataclasses.replace(settings, status="file",
                               hidden_runs=tuple(mark for mark in settings.hidden_runs if mark[0] != run_id))


def without_hidden_runs(settings: AgentsSettings) -> AgentsSettings:
    """The wipe: every mark goes (the runs they named are no longer in the store)."""
    return dataclasses.replace(settings, hidden_runs=())


# --- 5.3 E2b item 7: "Mark finished" marks ------------------------------------------------------------------------------------
# One mark per run: the time it was marked (the collector's clock, or the run's newest activity when that is later). The
# rule that reads them is projections.finished_mark_holds (through projections.apply_marks): an idle run with a mark in
# force is in the Finished fold (as a "done" label puts it) on the board and in the status answer, never Your turn, until a
# new turn starts. The marks live in their own file, agents-finished-runs.json, in the hide marks' format ({"version": 1,
# "runs": [[run, ts], ...]}, load_hidden_runs / hidden_runs_bytes, the same bound), written by the same collector-only
# writer (save, only once a mark was made). A collector from before E2b never opens it. The wipe clears them.
FINISHED_RUNS_FILE = "agents-finished-runs.json"


def is_finish_change(body) -> bool:
    """5.3 E2b item 7: the shape {"run_id": ..., "finished": ...} (values checked by with_finished_run / the collector)."""
    return isinstance(body, dict) and set(body) == {"run_id", "finished"}


def with_finished_run(settings: AgentsSettings, run_id, marked_at) -> AgentsSettings:
    """A copy with `run_id` marked finished at `marked_at` (the newest mark; the oldest goes past MAX_HIDDEN_RUNS).
    ShapeError for a value that is not a run id or not a time. The caller (the collector) checks the run is idle."""
    if not (isinstance(run_id, str) and schema.UUID_RX.fullmatch(run_id)) or _parse_ts(marked_at) is None:
        raise ShapeError("not a finish change")
    marks = [mark for mark in settings.finished_runs if mark[0] != run_id] + [(run_id, marked_at)]
    return dataclasses.replace(settings, status="file", finished_runs=tuple(marks[-MAX_HIDDEN_RUNS:]))


def without_finished_run(settings: AgentsSettings, run_id) -> AgentsSettings:
    """Undo: a copy without `run_id`'s mark. ShapeError for a value that is not a run id."""
    if not (isinstance(run_id, str) and schema.UUID_RX.fullmatch(run_id)):
        raise ShapeError("not a finish change")
    return dataclasses.replace(settings, status="file",
                               finished_runs=tuple(mark for mark in settings.finished_runs if mark[0] != run_id))
