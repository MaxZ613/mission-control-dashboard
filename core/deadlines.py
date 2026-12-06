"""Deadline tracking for the V2 backend: parse deadlines.txt, compute task state, read the archive,
and (off by default) prune expired tasks.

Ported from modules/deadline_tracker_module.py (_parse_datetime, read_deadlines_file,
_prune_expired_from_file, refresh). Stdlib only. All times are naive local time, as in V1, and
`now` is always passed in. deadlines.txt holds personal data: nothing here logs task names.
"""

import hashlib
import logging
import os
import re
import stat
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

GRACE = timedelta(hours=1)
DATE_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")  # V1 order
COMPLETED_FLAGS = {"COMPLETED", "DONE", "FINISHED", "TRUE"}
RETRY_ATTEMPTS = 3
RETRY_DELAY_S = 0.05
ARCHIVE_LABEL = "COMPLETED / PRUNED (>1H POST-DEADLINE)"
ARCHIVE_PREFIX_RE = re.compile(r"^\[(?P<ts>[^\]]+)\]\s*(?P<rest>.*)$")
ARCHIVE_TS_PREFIX_RE = re.compile(rb"^\[[^\]]*\]\s*")


class DeadlinesUnreadable(Exception):
    """The file exists but could not be read. str(exc) is a short reason."""


class DeadlinesUnwritable(Exception):
    """The file could not be changed (read-only, locked, a failed write). str(exc) is a short reason, never a name."""


class TaskNotMarkable(Exception):
    """The task's status column holds other text than a completed flag: marking it would overwrite that text."""


class DeadlinesBusy(Exception):
    """Someone else kept changing the file while a task was being marked: the caller may try again."""


class TaskNotFound(Exception):
    """No listed task has that id (or there is no file)."""


class TaskNotEditable(Exception):
    """The task's line is not valid UTF-8 (a hand edit in another encoding): an edit would rewrite its name with U+FFFD,
    a change the user did not ask for, so it is refused. Remove and marking still work (they never re-encode the line)."""


class InvalidTask(Exception):
    """A task's fields were refused. `field` names the field ("name", "alias", "start", "deadline" or "body"), never the
    value; str(exc) is "invalid <field>"."""

    def __init__(self, field: str):
        super().__init__(f"invalid {field}")
        self.field = field


# One writer at a time inside this process: two quick clicks, or a prune and a click, can not interleave.
_WRITE_LOCK = threading.Lock()


def local_now() -> datetime:
    return datetime.now()


def parse_datetime(text: str) -> datetime | None:
    """Port of V1 _parse_datetime: three formats, surrounding whitespace allowed."""
    text = text.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def task_id(name: str, start: datetime, deadline: datetime) -> str:
    """Stable id from name, start and deadline only, so marking a task COMPLETED keeps it."""
    key = f"{name}|{start:%Y-%m-%d %H:%M:%S}|{deadline:%Y-%m-%d %H:%M:%S}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat()


def _iso_or_none(dt: datetime | None) -> str | None:
    """ISO text with the local offset, or None if there is no date or it cannot be converted."""
    if dt is None:
        return None
    try:
        return _iso(dt)
    except (OverflowError, OSError, ValueError):
        return None


def compute_task(name: str, alias: str, start: datetime, deadline: datetime, completed: bool, now: datetime) -> dict:
    """V1 `refresh` logic, in V1's order: completed, invalid_range, pending, active, grace."""
    total_s = (deadline - start).total_seconds()
    remaining_s = (deadline - now).total_seconds()
    if completed:
        state, progress, status = "completed", 0.0, "completed"
    elif total_s <= 0:
        state, progress, status = "invalid_range", 0.0, "red"
    elif now <= start:
        state, progress, status = "pending", 1.0, "green"
    elif remaining_s > 0:
        progress = max(0.0, min(1.0, remaining_s / total_s))
        state = "active"
        status = "green" if progress > 0.5 else "yellow" if progress >= 0.1 else "red"
    else:
        state, progress, status = "grace", 0.0, "red"
    return {
        "id": task_id(name, start, deadline),
        "name": name,
        "alias": alias,
        "start": _iso(start),
        "deadline": _iso(deadline),
        "completed": completed,
        "state": state,
        "progress": round(progress, 4),
        "status": status,
        "remaining_seconds": round(remaining_s, 1),
        "grace_remaining_seconds": round(max(0.0, (deadline + GRACE - now).total_seconds()), 1),
    }


def _with_retries(action, what: str):
    """Run `action()`, retrying PermissionError (V1 may be replacing the file at that moment)."""
    for attempt in range(1, RETRY_ATTEMPTS):
        try:
            return action()
        except PermissionError:
            logger.warning("%s: permission denied (attempt %d/%d); retrying", what, attempt, RETRY_ATTEMPTS)
            time.sleep(RETRY_DELAY_S)
    return action()  # last attempt: a PermissionError now propagates


def _read_lines(path: Path) -> list[str] | None:
    """Lines of a text file (utf-8-sig, errors replaced). None if the file does not exist."""

    def read():
        with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
            return handle.readlines()

    try:
        return _with_retries(read, "read")
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise DeadlinesUnreadable("permission denied") from exc
    except OSError as exc:
        raise DeadlinesUnreadable(type(exc).__name__) from exc


def _read_bytes(path: Path) -> bytes | None:
    def read():
        return path.read_bytes()

    try:
        return _with_retries(read, "read")
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise DeadlinesUnreadable("permission denied") from exc
    except OSError as exc:
        raise DeadlinesUnreadable(type(exc).__name__) from exc


def _split_task_line(stripped: str):
    """(name, alias, start, deadline, completed) for a task line, or None if it is not a usable one."""
    parts = [p.strip() for p in stripped.split("|")]
    if len(parts) < 4:
        return None
    start, deadline = parse_datetime(parts[2]), parse_datetime(parts[3])
    if start is None or deadline is None:
        return None
    try:  # extreme years overflow later (deadline + GRACE, astimezone): count such a line as unusable
        deadline + GRACE
        start.astimezone()
        deadline.astimezone()
    except (OverflowError, OSError, ValueError):
        return None
    completed = len(parts) >= 5 and parts[4].upper() in COMPLETED_FLAGS
    return parts[0], parts[1], start, deadline, completed


def _is_comment_or_blank(stripped: str) -> bool:
    return not stripped or stripped.startswith("#")


def read_deadlines(path: Path, now: datetime) -> dict:
    """Parse the deadlines file into task dicts. Read-only: expired tasks are left out, never removed."""
    lines = _read_lines(path)
    if lines is None:
        return {"tasks": [], "skipped_lines": 0, "file_found": False}

    entries = []
    skipped = 0
    for line in lines:
        stripped = line.strip()
        if _is_comment_or_blank(stripped):
            continue
        parsed = _split_task_line(stripped)
        if parsed is None:
            skipped += 1
            continue
        if now > parsed[3] + GRACE:
            continue  # past its grace hour: hidden (V1 would delete it; V2 does not while V1 runs)
        entries.append(parsed)

    seen: dict[str, int] = {}
    tasks = []
    for name, alias, start, deadline, completed in entries:  # file order, so duplicate suffixes are stable
        task = compute_task(name, alias, start, deadline, completed, now)
        count = seen.get(task["id"], 0) + 1
        seen[task["id"]] = count
        if count > 1:
            task["id"] = f"{task['id']}-{count}"
        tasks.append((deadline, task))
    tasks.sort(key=lambda item: item[0])  # stable: ties keep file order
    if skipped:
        logger.debug("deadlines: %d line(s) skipped as unusable", skipped)
    return {"tasks": [task for _, task in tasks], "skipped_lines": skipped, "file_found": True}


def _parse_archive_line(text: str):
    """(archived_at datetime | None, entry). Every entry has every key; unknown parts are None.

    Shape: `[timestamp] label: task line`. The label ends at the last ": " before the first "|",
    so a hand-written label such as "COMPLETED (Score: 100%)" still parses.
    """
    entry = {"archived_at": None, "label": None, "name": None, "alias": None, "start": None,
             "deadline": None, "raw": text}
    match = ARCHIVE_PREFIX_RE.match(text)
    if match is None:
        return None, entry
    rest = match["rest"]
    if rest.startswith(ARCHIVE_LABEL + ": "):  # V2's (and V1's) own label: split exactly there
        split_at = len(ARCHIVE_LABEL)
    else:  # a hand-written label: it ends at the last ": " before the first "|"
        split_at = rest.split("|", 1)[0].rfind(": ")
        if split_at < 0:
            return None, entry
    archived_at = parse_datetime(match["ts"])
    parts = [p.strip() for p in rest[split_at + 2:].split("|")]
    entry["archived_at"] = _iso_or_none(archived_at)
    entry["label"] = rest[:split_at].strip() or None
    if len(parts) >= 2:
        entry["name"], entry["alias"] = parts[0], parts[1]
    entry["start"] = _iso_or_none(parse_datetime(parts[2])) if len(parts) > 2 else None
    entry["deadline"] = _iso_or_none(parse_datetime(parts[3])) if len(parts) > 3 else None
    return archived_at if entry["archived_at"] else None, entry


def read_archive(path: Path) -> dict:
    """Parse deadlines_archive.txt, newest first. Entries that cannot be dated go last, in file order."""
    lines = _read_lines(path)
    if lines is None:
        return {"entries": [], "file_found": False}
    parsed_entries = []
    for line in lines:
        text = line.strip()
        if text:
            parsed_entries.append(_parse_archive_line(text))
    dated = sorted((e for e in parsed_entries if e[0] is not None), key=lambda e: e[0], reverse=True)
    undated = [e for e in parsed_entries if e[0] is None]
    return {"entries": [entry for _, entry in dated + undated], "file_found": True}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _archive_entry_key(line: bytes) -> bytes:
    """An archive line without its `[timestamp] ` prefix, for duplicate detection."""
    return ARCHIVE_TS_PREFIX_RE.sub(b"", line.strip(), count=1)


def _archive_payload(archive_path: Path, expired: list[bytes], stamp: str) -> bytes:
    """The bytes to append to the archive: entries not already in it, in the archive's line ending.

    Raises OSError if the archive cannot be read.
    """
    try:
        existing = archive_path.read_bytes()
    except FileNotFoundError:
        existing = b""
    first_break = existing.find(b"\n")
    eol = b"\r\n" if first_break > 0 and existing[first_break - 1:first_break] == b"\r" else b"\n"
    known = {_archive_entry_key(line) for line in existing.splitlines()}
    prefix = f"[{stamp}] {ARCHIVE_LABEL}: ".encode()
    label_prefix = f"{ARCHIVE_LABEL}: ".encode()
    payload = b""
    for line in expired:
        key = label_prefix + line
        if key in known:  # already archived (e.g. by an earlier aborted prune): never add a duplicate
            continue
        known.add(key)
        payload += prefix + line + eol
    if payload and existing and not existing.endswith((b"\n", b"\r")):
        payload = eol + payload  # the last hand-written line has no ending: do not glue onto it
    return payload


def prune_expired(path: Path, archive_path: Path, now: datetime) -> dict:
    """Move tasks more than GRACE past their deadline from `path` to the archive. Off by default.

    Order: append to the archive (skipping lines already there), write the kept lines to a temp
    file, re-check that the file still has the hash taken at the start, then os.replace. A crash
    or a concurrent edit can therefore leave an archived line that is still in the file (a task is
    never lost), and routine aborts do not add archive duplicates. Lines that are not expired
    tasks are kept byte for byte. The remaining race is only the instant between the final hash
    check and os.replace. Returns {"pruned": n} or {"pruned": 0, "aborted": reason}.
    """
    with _WRITE_LOCK:
        return _prune_locked(path, archive_path, now)


def _prune_locked(path: Path, archive_path: Path, now: datetime) -> dict:
    original = _read_bytes(path)
    if original is None:
        return {"pruned": 0}
    original_hash = _sha256(original)

    kept: list[bytes] = []
    expired: list[bytes] = []  # the original bytes of each expired line, without its ending
    for index, raw in enumerate(original.splitlines(keepends=True)):
        text = raw.decode("utf-8-sig" if index == 0 else "utf-8", errors="replace").strip()
        parsed = None if _is_comment_or_blank(text) else _split_task_line(text)
        if parsed is not None and now > parsed[3] + GRACE:
            body = raw[3:] if index == 0 and raw.startswith(b"\xef\xbb\xbf") else raw
            expired.append(body.strip())
        else:
            kept.append(raw)
    if not expired:
        return {"pruned": 0}

    try:
        payload = _archive_payload(archive_path, expired, now.strftime("%Y-%m-%d %H:%M:%S"))
        if payload:
            with open(archive_path, "ab") as archive:
                archive.write(payload)
    except OSError as exc:
        logger.warning("prune aborted: archive could not be written (%s)", type(exc).__name__)
        return {"pruned": 0, "aborted": "archive failed"}

    try:
        fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".deadlines-", suffix=".tmp")
    except OSError as exc:  # e.g. the folder is read-only; the archive step above has already run
        logger.warning("prune aborted: temp file could not be created (%s)", type(exc).__name__)
        return {"pruned": 0, "aborted": "temp failed"}
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.writelines(kept)
        try:
            os.chmod(temp_path, path.stat().st_mode & 0o777)
        except OSError:
            pass  # best effort: keep the original permissions where the platform supports it
        try:  # last check, right before the swap: did anyone change the file since we read it?
            current = _read_bytes(path)
        except DeadlinesUnreadable:
            current = None
        if current is None or _sha256(current) != original_hash:
            logger.warning("prune aborted: the file changed while pruning")
            temp_path.unlink(missing_ok=True)
            return {"pruned": 0, "aborted": "file changed"}
        _with_retries(lambda: os.replace(temp_path, path), "replace")
    except OSError as exc:
        logger.warning("prune aborted: could not replace the file (%s)", type(exc).__name__)
        temp_path.unlink(missing_ok=True)
        return {"pruned": 0, "aborted": "replace failed"}
    return {"pruned": len(expired)}


_EOL_RE = re.compile(rb"(\r\n|\n|\r)\Z")


def _split_eol(raw: bytes) -> tuple[bytes, bytes]:
    """(a line's bytes without its line ending, the line ending: CRLF, LF, CR or empty for a last line with none)."""
    match = _EOL_RE.search(raw)
    return (raw[:match.start()], match.group()) if match else (raw, b"")


def _mark_line(body: bytes, completed: bool) -> bytes:
    """A task line (without its ending) with its status field (the 5th `|` column) set to COMPLETED, or removed.

    Works on the raw bytes, so everything else in the line stays as it was. A line that is already in the wanted
    state comes back unchanged.
    """
    parts = body.split(b"|")
    flagged = len(parts) >= 5 and parts[4].decode("utf-8", errors="replace").strip().upper() in COMPLETED_FLAGS
    if completed:
        if flagged:
            return body
        if len(parts) >= 5:
            if parts[4].strip():  # someone's own text in the status column: never overwrite it
                raise TaskNotMarkable
            parts[4] = b" COMPLETED" + (b" " if len(parts) > 5 else b"")  # keep the gap before an extra column
            return b"|".join(parts)
        return body.rstrip() + b" | COMPLETED"
    if not flagged:
        return body
    if len(parts) == 5:  # the flag is the last column: remove it
        del parts[4]
        return b"|".join(parts).rstrip()
    parts[4] = b" "  # a column follows: empty the slot so that column keeps its place
    return b"|".join(parts)


def _locate_task(lines: list[bytes], wanted_id: str, now: datetime) -> int | None:
    """The index of the line holding task `wanted_id`, numbering the tasks exactly as `read_deadlines` does (the
    same lines count, the same `-2` suffix for a duplicate), or None."""
    seen: dict[str, int] = {}
    for index, raw in enumerate(lines):
        text = raw.decode("utf-8-sig" if index == 0 else "utf-8", errors="replace").strip()
        if _is_comment_or_blank(text):
            continue
        parsed = _split_task_line(text)
        if parsed is None or now > parsed[3] + GRACE:
            continue
        name, _alias, start, deadline, _completed = parsed
        key = task_id(name, start, deadline)
        count = seen.get(key, 0) + 1
        seen[key] = count
        if (key if count == 1 else f"{key}-{count}") == wanted_id:
            return index
    return None


def set_task_completed(path: Path, wanted_id: str, completed: bool, now: datetime, *, clock=time.time) -> bool:
    """Mark the task with id `wanted_id` completed (or, with `completed=False`, not completed) in the file.

    Only that one line changes, and only its status field; every other byte (comments, blank lines, order, line
    endings, a BOM, other encodings, a missing final newline) is kept. The new content goes to a temp file in the same
    folder and replaces the file with os.replace (retrying a sharing violation), after a last check that nobody changed
    the file since it was read (then it starts again, a few times). One writer at a time. Nothing here logs a name.

    Before the write the file is backed up (`_ensure_backup`; `clock` gives epoch seconds for the backup's age).
    Returns True if the file was written, False if the task was already in the wanted state (nothing is written).
    Raises TaskNotFound, DeadlinesUnreadable (cannot be read), DeadlinesUnwritable (cannot be written) or
    DeadlinesBusy (the file kept changing).
    """
    with _WRITE_LOCK:
        for _ in range(RETRY_ATTEMPTS):
            original = _read_bytes(path)
            if original is None:
                raise TaskNotFound
            lines = original.splitlines(keepends=True)
            index = _locate_task(lines, wanted_id, now)
            if index is None:
                raise TaskNotFound
            raw = lines[index]
            body, eol = _split_eol(raw)  # a BOM on the first line stays inside `body`, untouched
            marked = _mark_line(body, completed)
            if marked == body:
                return False
            lines[index] = marked + eol
            _ensure_backup(path, original, clock)
            if _replace_if_unchanged(path, b"".join(lines), _sha256(original)):
                return True
        raise DeadlinesBusy


# --- Adding, editing and removing tasks (widgets W1) ---------------------------------------------------------------

NAME_MAX = 200
ALIAS_MAX = 60
YEAR_MIN, YEAR_MAX = 1900, 9999
BACKUP_MAX_AGE_S = 600.0  # a backup older than this is refreshed before the next change (one rolling copy)
BACKUP_FUTURE_SLACK_S = 60.0  # a backup dated this far in the future (a clock change) counts as stale, not as fresh
_FORM_DATE_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2})")
_FIELDS = ("name", "alias", "start", "deadline")
_BOM = b"\xef\xbb\xbf"


def backup_path(path: Path) -> Path:
    """The one rolling backup: `deadlines.txt.bak` next to the file."""
    return path.with_name(path.name + ".bak")


def _ensure_backup(path: Path, current: bytes | None, clock) -> None:
    """Before a change: copy `current` (the file's bytes as just read) to the backup, atomically, unless the backup is
    younger than BACKUP_MAX_AGE_S by its mtime. Nothing to back up for a missing file. Raises DeadlinesUnwritable
    ("backup failed") if the copy cannot be made, so the change is refused and nothing is written."""
    if current is None:
        return
    target = backup_path(path)
    try:
        info = os.lstat(target)  # never follows a link: a link to some fresh file is not a backup
        age = clock() - info.st_mtime
        # only a regular file is a backup: anything else in its place (a folder, a link) is replaced, or the change refused
        if stat.S_ISREG(info.st_mode) and -BACKUP_FUTURE_SLACK_S <= age <= BACKUP_MAX_AGE_S:
            return
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise DeadlinesUnwritable("backup failed") from exc
    try:
        fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".deadlines-bak-", suffix=".tmp")
    except OSError as exc:
        raise DeadlinesUnwritable("backup failed") from exc
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(current)
            handle.flush()
            os.fsync(handle.fileno())  # the copy is on disk before it replaces the old one
        _with_retries(lambda: os.replace(temp_path, target), "backup")
    except OSError as exc:
        _discard(temp_path)  # never leave a half-written copy behind
        raise DeadlinesUnwritable("backup failed") from exc


def _clean_text(value, field: str, max_len: int, min_len: int) -> str:
    """A name or alias as it is stored (stripped), or InvalidTask(field). Refused: not a string, too short or long, a
    `|` (V1's column separator), a line break or any other control character, a lone surrogate, a BOM character, or a
    leading `#` (V1 would read the line as a comment)."""
    if not isinstance(value, str):
        raise InvalidTask(field)
    text = value.strip()
    if not min_len <= len(text) <= max_len or text.startswith("#") or "|" in text or "\ufeff" in text:
        raise InvalidTask(field)
    if any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in text):
        raise InvalidTask(field)
    return text


def _usable(dt: datetime) -> bool:
    """The same checks `_split_task_line` makes, so a written date always reads back (Windows cannot convert some
    extreme years to local time)."""
    try:
        dt + GRACE
        dt.astimezone()
    except (OverflowError, OSError, ValueError):
        return False
    return True


def _clean_date(value, field: str) -> datetime:
    """`YYYY-MM-DDTHH:MM` or `YYYY-MM-DD HH:MM` (what an <input type="datetime-local"> gives), naive local time, years
    1900-9999, or InvalidTask(field)."""
    match = _FORM_DATE_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise InvalidTask(field)
    year, month, day, hour, minute = (int(part) for part in match.groups())
    if not YEAR_MIN <= year <= YEAR_MAX:
        raise InvalidTask(field)
    try:
        dt = datetime(year, month, day, hour, minute)
    except ValueError as exc:
        raise InvalidTask(field) from exc
    if not _usable(dt):
        raise InvalidTask(field)
    return dt


def validate_task(fields, now: datetime) -> tuple[str, str, datetime, datetime]:
    """(name, alias, start, deadline) from a request body, or InvalidTask naming the first bad field (never its value).

    `fields` must be a dict with exactly the keys name, alias, start and deadline. The start must be strictly before the
    deadline, and the deadline may not be more than GRACE in the past: such a task would be hidden at once (and V1 would
    move it to the archive), so it could never be seen or edited.
    """
    if not isinstance(fields, dict) or set(fields) != set(_FIELDS):
        missing = [key for key in _FIELDS if isinstance(fields, dict) and key not in fields]
        raise InvalidTask(missing[0] if missing else "body")
    name = _clean_text(fields["name"], "name", NAME_MAX, 1)
    alias = _clean_text(fields["alias"], "alias", ALIAS_MAX, 0)
    start = _clean_date(fields["start"], "start")
    deadline = _clean_date(fields["deadline"], "deadline")
    if start >= deadline or now > deadline + GRACE:
        raise InvalidTask("deadline")
    return name, alias, start, deadline


def _task_text(task: tuple[str, str, datetime, datetime]) -> bytes:
    """The first four columns of a new or edited line: `name | alias | YYYY-MM-DD HH:MM | YYYY-MM-DD HH:MM` in UTF-8."""
    name, alias, start, deadline = task
    return f"{name} | {alias} | {start:%Y-%m-%d %H:%M} | {deadline:%Y-%m-%d %H:%M}".encode()


def _file_eol(content: bytes) -> bytes:
    """The file's own line ending, detected as `_archive_payload` does: CRLF if the first break follows a CR, else LF."""
    first_break = content.find(b"\n")
    return b"\r\n" if first_break > 0 and content[first_break - 1:first_break] == b"\r" else b"\n"


def _id_at(lines: list[bytes], wanted: int, task: tuple[str, str, datetime, datetime], now: datetime) -> str | None:
    """The id `read_deadlines` gives `task`, just written on line `wanted`: its base id, or with the `-2`, `-3` suffix
    when earlier lines hold the same task. Found through `_locate_task`, so both number the tasks the same way. None if
    that line is not a listed task (validation makes that impossible)."""
    key = task_id(task[0], task[2], task[3])
    for count in range(1, len(lines) + 1):
        candidate = key if count == 1 else f"{key}-{count}"
        if _locate_task(lines, candidate, now) == wanted:
            return candidate
    return None


def _change(path: Path, now: datetime, clock, build):
    """The shared write loop of add, edit and remove: under the lock, read the file, let `build(original)` return
    (new content, result) or raise, back up the file, then swap the new content in if the file is unchanged (else
    start again, RETRY_ATTEMPTS times, then DeadlinesBusy). A `build` that returns content None writes nothing."""
    with _WRITE_LOCK:
        for _attempt in range(RETRY_ATTEMPTS):
            original = _read_bytes(path)
            content, result = build(original)
            if content is None:
                return result
            _ensure_backup(path, original, clock)
            if _replace_if_unchanged(path, content, None if original is None else _sha256(original)):
                return result
        raise DeadlinesBusy  # every attempt lost the race


def add_task(path: Path, fields, now: datetime, *, clock=time.time) -> str:
    """Append a task line in the file's own line ending (a missing final line ending is added first; a missing file is
    created, with LF). Every existing byte is kept. Returns the new task's id. Raises InvalidTask, DeadlinesBusy,
    DeadlinesUnreadable or DeadlinesUnwritable. `clock` (epoch seconds) dates the backup."""
    task = validate_task(fields, now)

    def build(original: bytes | None):
        existing = original or b""
        eol = _file_eol(existing)
        gap = b"" if existing in (b"", _BOM) or existing.endswith((b"\n", b"\r")) else eol
        lines = (existing + gap + _task_text(task) + eol).splitlines(keepends=True)
        return b"".join(lines), _id_at(lines, len(lines) - 1, task, now)

    return _change(path, now, clock, build)


def edit_task(path: Path, wanted_id: str, fields, now: datetime, *, clock=time.time) -> str:
    """Replace the first four columns of task `wanted_id`'s line; its status column and any later ones are kept byte for
    byte, as is a BOM and every other line. Returns the task's new id (numbered as `read_deadlines` would, duplicate
    suffix included). An edit that changes nothing writes nothing. Seconds in the line's times are dropped (V1 writes
    HH:MM). Raises TaskNotFound, TaskNotEditable (the line is not UTF-8), InvalidTask, DeadlinesBusy, DeadlinesUnreadable
    or DeadlinesUnwritable."""
    task = validate_task(fields, now)

    def build(original: bytes | None):
        if original is None:
            raise TaskNotFound
        lines = original.splitlines(keepends=True)
        index = _locate_task(lines, wanted_id, now)
        if index is None:
            raise TaskNotFound
        body, eol = _split_eol(lines[index])
        bom = _BOM if index == 0 and body.startswith(_BOM) else b""
        try:
            body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TaskNotEditable from exc
        rest = body.split(b"|")[4:]
        lines[index] = bom + _task_text(task) + (b" |" + b"|".join(rest) if rest else b"") + eol
        content = b"".join(lines)
        new_id = _id_at(lines, index, task, now)
        return (None if content == original else content), new_id

    return _change(path, now, clock, build)


def remove_task(path: Path, wanted_id: str, now: datetime, *, clock=time.time) -> None:
    """Delete task `wanted_id`'s line, its line ending included. Every other byte is kept, with one deliberate exception:
    removing line one of a file that starts with a BOM drops the BOM. V1 opens the file as utf-8 (not utf-8-sig), so a
    BOM moved onto the next line would hide a leading `#` from it and turn a comment into a live task. Not archived: the
    backup is the safety net. Raises TaskNotFound, DeadlinesBusy, DeadlinesUnreadable or DeadlinesUnwritable."""

    def build(original: bytes | None):
        if original is None:
            raise TaskNotFound
        lines = original.splitlines(keepends=True)
        index = _locate_task(lines, wanted_id, now)
        if index is None:
            raise TaskNotFound
        del lines[index]  # line one's BOM goes with it (see above)
        return b"".join(lines), None

    _change(path, now, clock, build)


def _replace_if_unchanged(path: Path, content: bytes, original_hash: str | None) -> bool:
    """Write `content` to a temp file next to `path` and swap it in, unless the file no longer has `original_hash`
    (then False). `original_hash` None means the file was missing and must still be. Raises DeadlinesUnwritable if it
    cannot be written."""
    try:
        fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".deadlines-", suffix=".tmp")
    except OSError as exc:
        raise DeadlinesUnwritable(type(exc).__name__) from exc
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp_path, path.stat().st_mode & 0o777)
        except OSError:
            pass  # best effort: keep the original permissions where the platform supports it
        current = _read_bytes(path)  # the last check, right before the swap
        if original_hash is None and current is None:  # the file was missing and still is: nothing to compare
            current, original_hash = b"", _sha256(b"")
        if current is None or _sha256(current) != original_hash:
            _discard(temp_path)
            return False
        _with_retries(lambda: os.replace(temp_path, path), "replace")
    except DeadlinesUnreadable:  # the last check could not read the file
        _discard(temp_path)
        raise
    except OSError as exc:
        _discard(temp_path)
        raise DeadlinesUnwritable(type(exc).__name__) from exc
    return True


def _discard(temp_path: Path) -> None:
    """Remove a temp file we made, whatever its permissions; never raises (it runs while another error is in flight)."""
    try:
        os.chmod(temp_path, 0o600)  # a copy of a read-only file's mode could not be deleted on Windows
        temp_path.unlink(missing_ok=True)
    except OSError:
        pass
