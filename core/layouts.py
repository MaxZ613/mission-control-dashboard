"""Dashboard layouts for the V2 backend: the document's structure and a small JSON file store.

One document: `{"version": 2, "active": "<layout id>" | null, "layouts": [layout, ...]}`, saved as a whole by the
frontend (stage 2 plan D2). A layout is `{id, name, hint, builtin?, items: [{id, widget, x, y, w, h, settings?}]}` on a
12-column grid. The backend checks STRUCTURE only (sizes, ranges, id patterns); overlaps and unknown widget ids are the
frontend's business (an unknown widget renders "Widget not available"). The file is `dashboard-layouts.json`: it holds
the user's own arrangement and per-card settings, so it is gitignored and its values are never logged. A missing or
invalid file falls back to the empty document. Writes are atomic (a temp file in the same directory, then os.replace),
retried on a sharing violation, and happen under a lock. Stdlib + pydantic only; the same store pattern as
core/widget_settings.py.
"""

import json
import logging
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, StringConstraints, ValidationError, field_validator, model_validator

logger = logging.getLogger(__name__)

FILE_VERSION = 2
COLUMNS = 12
MAX_LAYOUTS = 30
MAX_ITEMS = 40
MAX_ROWS = 24  # tallest card
MAX_Y = 500
MAX_SETTINGS_DEPTH = 16  # nesting inside one card's settings (deeper values would hit the JSON encoder's recursion limit)
MAX_BYTES = 256 * 1024  # the whole document, serialised
RETRY_ATTEMPTS = 4
RETRY_DELAY_S = 0.05

LAYOUT_ID = r"^[a-z0-9-]{1,40}$"
WIDGET_ID = r"^[a-z0-9_-]{1,40}$"
ITEM_ID = r"^[a-z0-9_-]{1,48}$"  # "<widget>-<n>"


def _no_constant(name: str) -> float:
    raise ValueError("not a finite number")


def parse(raw: str | bytes) -> object:
    """json.loads that refuses NaN and Infinity (Python accepts them, JSON does not; they would break every later GET)."""
    return json.loads(raw, parse_constant=_no_constant)


class LayoutsUnwritable(Exception):
    """The layouts file could not be written. str(exc) is the exception type, never a path or a value."""


class LayoutsTooLarge(ValueError):
    """The document is over MAX_BYTES."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Item(_Model):
    id: Annotated[StrictStr, StringConstraints(pattern=ITEM_ID)]
    widget: Annotated[StrictStr, StringConstraints(pattern=WIDGET_ID)]
    x: Annotated[StrictInt, Field(ge=0)]
    y: Annotated[StrictInt, Field(ge=0, le=MAX_Y)]
    w: Annotated[StrictInt, Field(ge=1, le=COLUMNS)]
    h: Annotated[StrictInt, Field(ge=1, le=MAX_ROWS)]
    settings: dict[str, Any] | None = None

    @field_validator("settings", mode="after")
    @classmethod
    def _shallow(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        stack: list[tuple[Any, int]] = [(value, 1)]  # iterative: a deep value must not recurse here either
        while stack:
            current, depth = stack.pop()
            if isinstance(current, float) and not math.isfinite(current):
                raise ValueError("settings hold a number that is not finite")
            if isinstance(current, dict):
                children = list(current.values())
            elif isinstance(current, list):
                children = current
            else:
                continue
            if depth > MAX_SETTINGS_DEPTH:
                raise ValueError("settings nested too deeply")
            stack.extend((child, depth + 1) for child in children)
        return value

    @model_validator(mode="after")
    def _inside_the_grid(self) -> "Item":
        if self.x + self.w > COLUMNS:
            raise ValueError("outside the grid")
        return self


class Layout(_Model):
    id: Annotated[StrictStr, StringConstraints(pattern=LAYOUT_ID)]
    name: Annotated[StrictStr, StringConstraints(min_length=1, max_length=60)]
    hint: Annotated[StrictStr, StringConstraints(max_length=120)] = ""
    builtin: Literal["overview", "focus", "markets", "agents"] | None = None
    items: Annotated[list[Item], Field(max_length=MAX_ITEMS)]

    @model_validator(mode="after")
    def _builtin_is_its_own_id(self) -> "Layout":
        if self.builtin is not None and self.builtin != self.id:
            raise ValueError("builtin must equal the id")
        return self

    @field_validator("items", mode="after")
    @classmethod
    def _unique_items(cls, value: list[Item]) -> list[Item]:
        ids = [item.id for item in value]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate item id")
        return value


class Document(_Model):
    version: Literal[2]
    active: Annotated[StrictStr, StringConstraints(pattern=LAYOUT_ID)] | None
    layouts: Annotated[list[Layout], Field(max_length=MAX_LAYOUTS)]

    @field_validator("layouts", mode="after")
    @classmethod
    def _unique_layouts(cls, value: list[Layout]) -> list[Layout]:
        ids = [layout.id for layout in value]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate layout id")
        return value


def empty() -> dict[str, Any]:
    """The document when nothing is saved."""
    return {"version": FILE_VERSION, "active": None, "layouts": []}


def _clean(layout: dict[str, Any]) -> dict[str, Any]:
    """Drop the optional keys that are absent (builtin, settings) so a round trip returns what was sent."""
    if layout.get("builtin") is None:
        layout.pop("builtin", None)
    for item in layout["items"]:
        if item.get("settings") is None:
            item.pop("settings", None)
    return layout


def validate(value: object) -> dict[str, Any]:
    """The cleaned document. pydantic's ValidationError for a bad structure, LayoutsTooLarge over MAX_BYTES."""
    document = Document.model_validate(value).model_dump()
    document["layouts"] = [_clean(layout) for layout in document["layouts"]]
    if len(json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")) > MAX_BYTES:  # compact, as a client sends it
        raise LayoutsTooLarge("too large")
    return document


def error_field(exc: ValidationError) -> str:
    """Where the first problem is ("layouts.items.x"), never the submitted value. List indexes are left out."""
    errors = exc.errors()
    loc = [part for part in (errors[0].get("loc", ()) if errors else ()) if isinstance(part, str)]
    if errors and errors[0].get("type") == "extra_forbidden":
        loc = loc[:-1]  # the last part is a key the client chose: name its parent only
    return ".".join(loc) or "body"


class LayoutStore:
    """The layouts document, in memory and in a JSON file. Thread-safe. `path=None` keeps it in memory only."""

    def __init__(self, path: Path | None):
        self._path = path
        self._lock = threading.Lock()
        self._document = empty()
        self._load()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError):
            logger.warning("layouts: the file could not be read; using the empty document")
            return
        try:
            self._document = validate(parse(text))
        except (ValueError, RecursionError):  # not JSON, a bad structure (ValidationError is a ValueError) or too large
            logger.warning("layouts: the file is not a valid layouts document; using the empty document")

    def get(self) -> dict[str, Any]:
        """A copy of the current document."""
        with self._lock:
            return json.loads(json.dumps(self._document))

    def set(self, value: object) -> dict[str, Any]:
        """Validate and save the whole document; returns what was saved. ValidationError, LayoutsTooLarge or
        LayoutsUnwritable. Nothing changes, in memory or on disk, unless the write succeeded."""
        cleaned = validate(value)
        with self._lock:
            self._write(cleaned)
            self._document = cleaned
        return json.loads(json.dumps(cleaned))

    def _write(self, document: dict[str, Any]) -> None:
        if self._path is None:
            return
        temp_path: Path | None = None
        try:
            handle, name = tempfile.mkstemp(prefix=self._path.name + ".", suffix=".tmp", dir=self._path.parent)
            temp_path = Path(name)
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(document, stream, indent=2, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            self._replace(temp_path)
            temp_path = None
        except OSError as exc:
            logger.warning("layouts: could not write the file (%s)", type(exc).__name__)
            raise LayoutsUnwritable(type(exc).__name__) from exc
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    def _replace(self, temp_path: Path) -> None:
        """os.replace, retrying PermissionError (a sharing violation while something else has the file open)."""
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                os.replace(temp_path, self._path)
                return
            except PermissionError:
                if attempt == RETRY_ATTEMPTS:
                    raise
                logger.warning("layouts: permission denied (attempt %d/%d); retrying", attempt, RETRY_ATTEMPTS)
                time.sleep(RETRY_DELAY_S)
