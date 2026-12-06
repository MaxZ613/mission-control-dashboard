"""Read-only tail of the global telemetry log (pipeline.log), parsed the way V1 parses it.

Ported from main.py (update_pipeline_log). V1 also CREATES the file with sample lines and prunes / rewrites it once
a second (not atomically); V2 never does any of that: the file is opened in "rb" mode only, is never created, and
whatever state it is found in (missing, empty, half-written, UTF-16 appends, huge) gives a valid result, never an
exception. The file holds real activity text: nothing in this module logs or returns anything but the parsed lines.
"""

import logging
import re
import threading
import time
from pathlib import Path

from core.cache import to_iso, utc_now

logger = logging.getLogger(__name__)

# The global telemetry log every agent appends to (CLAUDE.md §2), under the user's home folder, not a fixed account.
PIPELINE_LOG_PATH = Path.home() / ".gemini" / "antigravity" / "scratch" / "pipeline.log"
MAX_BUFFER = 100  # V1's MAX_LOG_LINES: what the frontend shows as "N / 100"
TAIL_BYTES = 256 * 1024  # read at most this much from the end of the file
MAX_ENTRY_CHARS = 2000
MAX_TAGS = 16
MAX_TAG_CHARS = 32
MIN_LIMIT, MAX_LIMIT = 1, 500
RETRY_DELAY_S = 0.05  # V1 rewrites the file in place: one short retry rides out an empty or locked moment

_ENTRY_START = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]")  # V1's rule for where a new entry begins
_TIME = re.compile(r"\[(\d{2}):(\d{2}):(\d{2})\]")
_TAG = re.compile(r"\s*\[([^\[\]]{1,%d})\]" % MAX_TAG_CHARS)

_state_lock = threading.Lock()
_last_error: str | None = None  # so a repeated read error logs one WARNING, not one per request


def _clamp(limit) -> int:
    try:
        limit = int(limit)
    except (TypeError, ValueError, OverflowError):
        limit = MAX_BUFFER
    return max(MIN_LIMIT, min(MAX_LIMIT, limit))


def _cut(text: str) -> str:
    return text if len(text) <= MAX_ENTRY_CHARS else text[:MAX_ENTRY_CHARS] + "…"


def _read_tail(path: Path, max_bytes: int) -> tuple[bytes, bool]:
    """The last `max_bytes` of the file, starting at a line boundary. (data, truncated). Read-only."""
    with open(path, "rb") as handle:
        size = handle.seek(0, 2)
        start = max(0, size - max_bytes)
        handle.seek(max(0, start - 1))  # one byte before the window: was the window cut at a line start?
        data = handle.read()
    if start == 0:
        return data, False
    previous, data = data[:1], data[1:]
    if previous != b"\n":  # the window begins mid-line: drop that partial line (and any split UTF-8 character in it)
        newline = data.find(b"\n")
        data = data[newline + 1:] if newline >= 0 else b""
    return data, True


def _lines(data: bytes) -> list[str]:
    """V1's cleanup: NULs out (PowerShell's UTF-16 appends), UTF-8 with replacement, a leading BOM out, then
    split, strip, drop blanks."""
    text = data.replace(b"\x00", b"").decode("utf-8", errors="replace")
    for bom in ("\ufeff", "\ufffd\ufffd"):  # "\ufffd\ufffd" is what the bytes FF FE / FE FF become
        if text.startswith(bom):
            text = text[len(bom):]
            break
    return [line.strip() for line in text.splitlines() if line.strip()]


def _entries(lines: list[str]) -> list[str]:
    """V1's re-joining: a line that does not start with [HH:MM:SS] continues the previous entry (one space)."""
    entries: list[str] = []
    current = ""
    for line in lines:
        if _ENTRY_START.match(line):
            if current:
                entries.append(current)
            current = line
        elif current:
            current += " " + line
        else:
            current = line
    if current:
        entries.append(current)
    return entries


def _structure(raw: str) -> dict:
    match = _TIME.match(raw)
    if not match:
        return {"raw": _cut(raw), "time": None, "tags": [], "message": _cut(raw)}
    hours, minutes, seconds = (int(part) for part in match.groups())
    if hours > 23 or minutes > 59 or seconds > 59:  # [99:99:99] still starts an entry (V1) but is not a time
        return {"raw": _cut(raw), "time": None, "tags": [], "message": _cut(raw)}
    position, tags = match.end(), []
    while len(tags) < MAX_TAGS:
        tag = _TAG.match(raw, position)
        if not tag:
            break
        tags.append(tag.group(1))
        position = tag.end()
    return {"raw": _cut(raw), "time": ":".join(match.groups()), "tags": tags, "message": _cut(raw[position:].strip())}


def _note(error: str | None) -> None:
    global _last_error
    with _state_lock:
        changed = error != _last_error
        _last_error = error
    if error is not None and changed:
        logger.warning("pipeline log read failed: %s", error)  # the exception type only: never its text or the path


def read_log(path, limit=MAX_BUFFER, *, max_bytes=TAIL_BYTES, clock=utc_now) -> dict:
    """{entries: [{raw, time | null, tags, message}], total, max_buffer, file_found, truncated, read_at, error | null}.
    The last `limit` (1-500) entries, oldest first. Never raises, never writes, never creates anything."""
    limit = _clamp(limit)
    result = {"entries": [], "total": 0, "max_buffer": MAX_BUFFER, "file_found": False, "truncated": False,
              "read_at": to_iso(clock()), "error": None}
    data, truncated = b"", False
    for attempt in range(2):
        try:
            data, truncated = _read_tail(Path(path), max(1, int(max_bytes)))
        except FileNotFoundError:
            _note(None)
            return result  # not an error: V1 has not created it yet, or it is gone
        except PermissionError:  # a Windows sharing violation while V1 rewrites the file
            data = None
        except OSError as exc:
            result["file_found"] = True
            result["error"] = f"read failed: {type(exc).__name__}"
            _note(result["error"])
            return result
        if data:
            break
        if attempt == 0:
            time.sleep(RETRY_DELAY_S)  # empty (V1 has just truncated it) or locked: try once more
    result["file_found"] = True
    if data is None:
        result["error"] = "read failed: PermissionError"
        _note(result["error"])
        return result
    _note(None)
    entries = _entries(_lines(data))
    result["entries"] = [_structure(entry) for entry in entries[-limit:]]
    result["total"] = len(entries)
    result["truncated"] = truncated
    return result
