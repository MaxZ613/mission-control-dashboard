"""One safe save for every small file the backend and the tools rewrite (5.3 FX1, the user's "extend, don't patch
around": one contract per concern, written down once).

The contract: a reader never sees half a file, and a failed save leaves the old file as it was.
- The new content goes to a temp file in the same folder (so the replace never crosses a drive), is flushed and
  fsync'd, then `os.replace`d over the target (atomic on Windows and POSIX).
- The replace is tried again a few times on a PermissionError: on Windows another process reading the file at that
  moment (the server, the watcher, an editor) makes the replace fail with a sharing error for a short while.
- Whatever fails, the temp file is removed and the error is raised; the target is untouched.
- Options: `expect` (the bytes the caller read earlier: if the file now holds anything else, `Changed` is raised and
  nothing is written; the hook installer uses it so it never overwrites a change Claude Code made meanwhile),
  `harden` (a callable run on the temp file before the replace, e.g. `winsec.harden_file`, so the file is private
  from its first moment), `private` (the temp file is created exclusively with mode 0o600) and `temp_suffix`.
`write_json` is `write_bytes` of `json.dumps`, with the caller's own formatting (no change to what any file holds).

Stdlib only. Callers that need different steps (an exclusive first create that must never overwrite, a two-phase
rotation, a hash re-check under a lock) keep their own code; the step report lists them (docs/briefs/s5-3-fx1-report.md).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable

TRIES, PAUSE_S = 3, 0.05  # a reader may hold the file a moment on Windows


class Changed(Exception):
    """The file no longer holds the bytes the caller expected: nothing was written."""


def temp_path(path: Path, temp_suffix: str | None = None) -> Path:
    """The temp file beside `path`: `<name>.<pid>.tmp` unless the caller names its own suffix."""
    path = Path(path)
    return path.with_name(path.name + (temp_suffix if temp_suffix is not None else f".{os.getpid()}.tmp"))


def _replace(temp: Path, path: Path, tries: int, pause_s: float) -> None:
    for attempt in range(tries):
        try:
            os.replace(temp, path)
            return
        except PermissionError:  # a Windows sharing error while a reader holds the file
            if attempt + 1 < tries:
                time.sleep(pause_s)
                continue
            raise


def write_bytes(path: Path, data: bytes, *, tries: int = TRIES, pause_s: float = PAUSE_S, expect: bytes | None = None,
                harden: Callable[[Path], None] | None = None, private: bool = False, make_dirs: bool = False,
                temp_suffix: str | None = None) -> None:
    """Write `data` to `path` whole or not at all (the module's contract). Raises OSError when the save failed (the
    old file is then as it was and no temp file is left) and `Changed` on an `expect` mismatch."""
    path = Path(path)
    if make_dirs:
        path.parent.mkdir(parents=True, exist_ok=True)
    temp = temp_path(path, temp_suffix)
    fd = None
    if private:  # opened before the cleanup below: a temp file another process made meanwhile is never removed
        temp.unlink(missing_ok=True)
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    try:
        handle = os.fdopen(fd, "wb") if fd is not None else open(temp, "wb")
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if harden is not None:
            harden(temp)
        if expect is not None:
            now = path.read_bytes() if path.exists() else None
            if now != expect:
                raise Changed(f"{path.name} changed since it was read")
        _replace(temp, path, max(1, tries), pause_s)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_json(path: Path, value, *, indent: int | None = None, separators: tuple[str, str] | None = None,
               ensure_ascii: bool = True, newline: str = "", line_end: str = "\n", **options) -> None:
    """`write_bytes` of `json.dumps(value, ...)` plus `newline` at the end; each "\\n" in the text is written as
    `line_end` (os.linesep reproduces what a text-mode write gave). UTF-8. Same errors as write_bytes."""
    text = json.dumps(value, indent=indent, separators=separators, ensure_ascii=ensure_ascii) + newline
    if line_end != "\n":
        text = text.replace("\n", line_end)
    write_bytes(path, text.encode("utf-8"), **options)
