"""Widget settings for the V2 backend: per-widget schemas and a small JSON file store.

One entry per widget id ("markets", "weather"), shared by every layout (the refresher fetches on its own schedule and the
stream pushes one payload per source, so the backend must know the choices). The file is `dashboard-settings.json`:
`{"version": 1, "widgets": {"<id>": {...}}}`. It holds a location, which is personal, so it is gitignored and its values
are never logged. A missing or invalid file (or entry) falls back to the defaults. Writes are atomic (a temp file in the
same directory, then os.replace) and happen under a lock. Stdlib + pydantic only.

Adding settings to another widget: write its pydantic model, give it a default, and add it to WIDGETS.
"""

import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr, StringConstraints, ValidationError, field_validator

from core.finance import SYMBOL_PATTERN, TRACKED
from core.weather import DEFAULT_LOCATION

logger = logging.getLogger(__name__)

FILE_VERSION = 1
MAX_SYMBOLS = 8
MAX_NAME = 80
RETRY_ATTEMPTS = 4
RETRY_DELAY_S = 0.05
_STATION = re.compile(r"^[A-Z0-9]{4}$")
_SYMBOL = re.compile(SYMBOL_PATTERN)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")



class UnknownWidget(KeyError):
    """No settings are defined for this widget id."""


class SettingsUnwritable(Exception):
    """The settings file could not be written. str(exc) is the exception type, never a path or a value."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MarketsSettings(_Model):
    """The symbols the Markets card follows: 1 to 8, upper-cased, no duplicates, order kept."""

    symbols: list[StrictStr]

    @field_validator("symbols", mode="after")
    @classmethod
    def _clean(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            symbol = raw.strip().upper()
            if not _SYMBOL.fullmatch(symbol):
                raise ValueError("invalid symbol")
            if symbol not in cleaned:
                cleaned.append(symbol)
        if not 1 <= len(cleaned) <= MAX_SYMBOLS:
            raise ValueError(f"between 1 and {MAX_SYMBOLS} symbols")
        return cleaned


Latitude = Annotated[StrictFloat | StrictInt, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[StrictFloat | StrictInt, Field(ge=-180, le=180, allow_inf_nan=False)]


class Location(_Model):
    name: Annotated[StrictStr, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NAME)]
    latitude: Latitude
    longitude: Longitude
    station: StrictStr | None = None

    @field_validator("name", mode="after")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value or _CONTROL.search(value):
            raise ValueError("invalid name")
        return value

    @field_validator("latitude", "longitude", mode="after")
    @classmethod
    def _finite(cls, value: float) -> float:
        if isinstance(value, bool) or not math.isfinite(value):
            raise ValueError("not a finite number")
        return float(value)

    @field_validator("station", mode="after")
    @classmethod
    def _station(cls, value: str | None) -> str | None:
        if value is not None and not _STATION.fullmatch(value):
            raise ValueError("invalid station")
        return value


class WeatherSettings(_Model):
    location: Location


# widget id -> (model, default value). The defaults equal the behaviour before settings existed.
WIDGETS: dict[str, tuple[type[_Model], dict[str, Any]]] = {
    "markets": (MarketsSettings, {"symbols": list(TRACKED)}),
    "weather": (WeatherSettings, {"location": dict(DEFAULT_LOCATION)}),
}


def defaults() -> dict[str, dict[str, Any]]:
    """A fresh copy of every widget's default settings."""
    return {widget: model.model_validate(value).model_dump() for widget, (model, value) in WIDGETS.items()}


def validate(widget: str, value: object) -> dict[str, Any]:
    """The cleaned settings for `widget` (upper-cased symbols, ...). UnknownWidget, or pydantic's ValidationError."""
    if widget not in WIDGETS:
        raise UnknownWidget(widget)
    return WIDGETS[widget][0].model_validate(value).model_dump()


def error_field(exc: ValidationError) -> str:
    """Where the first problem is ("symbols", "location.latitude"), never the submitted value."""
    errors = exc.errors()
    path = ".".join(str(part) for part in errors[0].get("loc", ()) if isinstance(part, str)) if errors else ""
    return path or "body"


class SettingsStore:
    """The settings of every widget, in memory and in a JSON file. Thread-safe.

    `path=None` keeps them in memory only. `revision(widget)` counts the saves of one widget (starting at 0), so a fetch
    can tell that the settings changed while it ran.
    """

    def __init__(self, path: Path | None):
        self._path = path
        self._lock = threading.Lock()
        self._values = defaults()
        self._unknown: dict[str, Any] = {}  # entries for widgets this version does not know: kept when the file is rewritten
        self._revisions = dict.fromkeys(WIDGETS, 0)
        self._load()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError):
            logger.warning("widget settings: the file could not be read; using the defaults")
            return
        try:
            body = json.loads(text)
        except ValueError:
            logger.warning("widget settings: the file is not valid JSON; using the defaults")
            return
        version = body.get("version") if isinstance(body, dict) else None
        widgets = body.get("widgets") if type(version) is int and version == FILE_VERSION else None  # (not True, which equals 1)
        if not isinstance(widgets, dict):
            logger.warning("widget settings: the file has an unknown format; using the defaults")
            return
        for widget, value in widgets.items():
            if widget not in WIDGETS:
                self._unknown[widget] = value
                continue
            try:
                self._values[widget] = validate(widget, value)
            except ValidationError:
                logger.warning("widget settings: the entry for %s is invalid; using its default", widget)

    def get(self, widget: str) -> dict[str, Any]:
        """A copy of the widget's current settings. UnknownWidget for an id without settings."""
        if widget not in WIDGETS:
            raise UnknownWidget(widget)
        with self._lock:
            return json.loads(json.dumps(self._values[widget]))

    def get_all(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._values))

    def snapshot(self, widget: str) -> tuple[int, dict[str, Any]]:
        """(revision, settings) read together, for a fetch that must know which settings it used."""
        if widget not in WIDGETS:
            raise UnknownWidget(widget)
        with self._lock:
            return self._revisions[widget], json.loads(json.dumps(self._values[widget]))

    def revision(self, widget: str) -> int:
        if widget not in WIDGETS:
            raise UnknownWidget(widget)
        with self._lock:
            return self._revisions[widget]

    def set(self, widget: str, value: object) -> dict[str, Any]:
        """Validate and save one widget's settings; returns what was saved. UnknownWidget, ValidationError or
        SettingsUnwritable. Nothing changes, in memory or on disk, unless the write succeeded."""
        cleaned = validate(widget, value)
        with self._lock:
            updated = {**self._values, widget: cleaned}
            self._write(updated)
            self._values = updated
            self._revisions[widget] += 1
        return json.loads(json.dumps(cleaned))

    def _write(self, values: dict[str, dict[str, Any]]) -> None:
        if self._path is None:
            return
        body = {"version": FILE_VERSION, "widgets": {**self._unknown, **values}}
        temp_path: Path | None = None
        try:
            handle, name = tempfile.mkstemp(prefix=self._path.name + ".", suffix=".tmp", dir=self._path.parent)
            temp_path = Path(name)
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(body, stream, indent=2, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            self._replace(temp_path)
            temp_path = None
        except OSError as exc:
            logger.warning("widget settings: could not write the file (%s)", type(exc).__name__)
            raise SettingsUnwritable(type(exc).__name__) from exc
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
                logger.warning("widget settings: permission denied (attempt %d/%d); retrying", attempt, RETRY_ATTEMPTS)
                time.sleep(RETRY_DELAY_S)
