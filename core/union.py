"""What the backend fetches, derived from the saved layouts (stage 2, G5: per-card settings).

Each Markets card holds its own symbols and each Weather card its own place in `items[].settings` of the layouts document;
the type-level settings (core/widget_settings.py) are the defaults a card without settings uses. The backend fetches the
UNION of every card's choice, bounded:
- finance: every Markets card's symbols across all layouts (the active layout first, then the others in document order, the
  cards of a layout in its order), de-duplicated, at most MAX_FINANCE_SYMBOLS; the symbols beyond the cap are dropped and
  reported (`capped`). The type-level default symbols follow, only into room that is left (never reported as capped);
- weather: one fetch per distinct place (`location_key`: the coordinates rounded to 0.01 degrees), at most
  MAX_WEATHER_LOCATIONS (the active layout first, then the others by how recently they were saved, ties in document order);
  the keys of the places beyond the cap are reported. The type-level default location is always a candidate (last).

Pure functions: no files, no network, nothing logged. A card whose settings are missing or invalid uses the defaults.
`UnionState` holds the current union for the refresher (thread-safe) and counts changes, so a fetch can tell that the union
changed while it ran.
"""

import math
import threading
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from core.widget_settings import validate as validate_settings

MAX_FINANCE_SYMBOLS = 16
MAX_WEATHER_LOCATIONS = 4
MARKETS = "markets"
WEATHER = "weather"


def location_key(latitude: float, longitude: float) -> str:
    """The key of a place: its coordinates in hundredths of a degree, "<lat>_<lon>" (whole numbers, rounded half up with
    floor(x * 100 + 0.5): the frontend computes the same expression, so both sides agree on every input, ties included)."""
    return f"{math.floor(latitude * 100 + 0.5)}_{math.floor(longitude * 100 + 0.5)}"


def key_of(location: Mapping[str, Any]) -> str:
    return location_key(location["latitude"], location["longitude"])


def layout_order(document: Mapping[str, Any], recency: Mapping[str, int] | None = None) -> list[Mapping[str, Any]]:
    """The layouts, the active one first; the rest in document order, or (with `recency`: layout id -> a counter that grows
    with every save) the most recently saved first, ties in document order."""
    layouts = list(document.get("layouts", []))
    active = document.get("active")
    first = [layout for layout in layouts if layout.get("id") == active]
    rest = [layout for layout in layouts if layout.get("id") != active]
    if recency is not None:
        rest.sort(key=lambda layout: -recency.get(layout.get("id"), 0))  # stable: equal counters keep document order
    return first + rest


def _cards(document: Mapping[str, Any], widget: str, recency: Mapping[str, int] | None) -> Iterable[Mapping[str, Any]]:
    for layout in layout_order(document, recency):
        for item in layout.get("items", []):
            if item.get("widget") == widget:
                yield item


def card_symbols(item: Mapping[str, Any], default: Sequence[str]) -> list[str]:
    """The symbols one Markets card follows: its own (cleaned the way the settings are), else the default."""
    settings = item.get("settings")
    if settings is None:
        return list(default)
    try:
        return list(validate_settings(MARKETS, settings)["symbols"])
    except (ValidationError, TypeError, ValueError):
        return list(default)


def card_location(item: Mapping[str, Any], default: Mapping[str, Any]) -> dict[str, Any]:
    """The place one Weather card shows: its own, else the default. A station in a card's own settings is dropped (the
    server picks the station, never the client); the default's own station is kept."""
    settings = item.get("settings")
    if settings is not None:
        try:
            location = dict(validate_settings(WEATHER, settings)["location"])
        except (ValidationError, TypeError, ValueError):
            return dict(default)
        if key_of(location) == key_of(default):
            return dict(default)  # the same place as the default: its station is known
        location["station"] = None
        return location
    return dict(default)


def finance_union(
    document: Mapping[str, Any],
    default_symbols: Sequence[str],
    cap: int = MAX_FINANCE_SYMBOLS,
) -> tuple[list[str], list[str]]:
    """(symbols to fetch, symbols dropped by the cap), both in the order met."""
    symbols: list[str] = []
    capped: list[str] = []
    for item in _cards(document, MARKETS, None):
        for symbol in card_symbols(item, default_symbols):
            if symbol in symbols or symbol in capped:
                continue
            (symbols if len(symbols) < cap else capped).append(symbol)
    for symbol in default_symbols:  # only into room that is left, and never reported
        if len(symbols) < cap and symbol not in symbols:
            symbols.append(symbol)
    return symbols, capped


def weather_union(
    document: Mapping[str, Any],
    default_location: Mapping[str, Any],
    recency: Mapping[str, int] | None = None,
    cap: int = MAX_WEATHER_LOCATIONS,
) -> tuple[list[dict[str, Any]], list[str]]:
    """(locations to fetch, keys of the places dropped by the cap). The first card of a place names it."""
    locations: dict[str, dict[str, Any]] = {}
    capped: list[str] = []
    for item in _cards(document, WEATHER, recency):
        location = card_location(item, default_location)
        key = key_of(location)
        if key in locations or key in capped:
            continue
        if len(locations) < cap:
            locations[key] = location
        else:
            capped.append(key)
    default_key = key_of(default_location)
    if default_key not in locations and len(locations) < cap:
        locations[default_key] = dict(default_location)
    return list(locations.values()), capped


def default_key_of(locations: Sequence[Mapping[str, Any]], default_location: Mapping[str, Any]) -> str | None:
    """Which place stands for "the" weather (the old payload shape's top level): the default location when it is fetched,
    else the first one."""
    keys = [key_of(location) for location in locations]
    wanted = key_of(default_location)
    if wanted in keys:
        return wanted
    return keys[0] if keys else None


class UnionState:
    """The union the refresher fetches now: `{"markets": {"symbols": [...], "capped": [...]}, "weather": {"locations": [...],
    "capped": [...], "default": <key>}}`, plus a revision per widget that grows whenever its value changes. Thread-safe;
    `snapshot` and `revision` have the shape of `SettingsStore`'s so a fetcher wrapper can use either."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, dict[str, Any]] = {
            MARKETS: {"symbols": [], "capped": []},
            WEATHER: {"locations": [], "capped": [], "default": None},
        }
        self._revisions = {MARKETS: 0, WEATHER: 0}

    def set(self, widget: str, value: dict[str, Any]) -> bool:
        """Takes `value` as the widget's union; True (and a new revision) when it differs from the current one."""
        with self._lock:
            same = _canonical(self._values[widget]) == _canonical(value)
            self._values[widget] = _copy(value)  # (the order may differ, e.g. after a layout was saved again)
            if same:
                return False
            self._revisions[widget] += 1
            return True

    def get(self, widget: str) -> dict[str, Any]:
        with self._lock:
            return _copy(self._values[widget])

    def snapshot(self, widget: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            return self._revisions[widget], _copy(self._values[widget])

    def revision(self, widget: str) -> int:
        with self._lock:
            return self._revisions[widget]


def _canonical(value: dict[str, Any]) -> dict[str, Any]:
    """What a union IS, regardless of the order its parts were met in (a change of order alone fetches nothing new)."""
    return {
        key: sorted(part, key=lambda item: key_of(item) if isinstance(item, dict) else item) if isinstance(part, list) else part
        for key, part in value.items()
    }


def _copy(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: [dict(item) if isinstance(item, dict) else item for item in part] if isinstance(part, list) else part
        for key, part in value.items()
    }
