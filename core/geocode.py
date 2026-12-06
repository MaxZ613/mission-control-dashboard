"""Place search for the weather location setting: a proxy for Open-Meteo's geocoding API.

The host is fixed here. The query is sent as a URL-encoded parameter and is never logged (it is what the user typed: a
place name is personal). Answers are cached for a few minutes per query, so a user typing and deleting does not repeat
calls. Stdlib + requests only.
"""

import collections
import logging
import math
import threading
import time
from collections.abc import Callable

import requests

from core.errors import SourceUnavailable

logger = logging.getLogger(__name__)

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
TIMEOUT_S = 5
MIN_QUERY = 2
MAX_QUERY = 100
MAX_RESULTS = 8
MAX_NAME = 80
CACHE_SIZE = 64
CACHE_TTL_S = 600.0


class RedactAccessLog(logging.Filter):
    """For uvicorn's access log: a request for /api/geocode is logged without its query string (the query is a place name
    the user typed). Every other record passes unchanged."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].split("?", 1)[0].rstrip("/") == "/api/geocode":
            record.args = (*args[:2], args[2].split("?", 1)[0] + "?q=<hidden>" if "?" in args[2] else args[2], *args[3:])
        return True


class GeocodeUnavailable(SourceUnavailable):
    """The geocoding service could not answer. str(exc) is a short reason without the query."""


_lock = threading.Lock()
_cache: "collections.OrderedDict[str, tuple[float, list[dict]]]" = collections.OrderedDict()


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def normalize(query: object) -> str | None:
    """The query as it is searched (trimmed, inner spaces collapsed), or None when it is not usable (not text, under
    MIN_QUERY characters, over MAX_QUERY, or holding control characters)."""
    if not isinstance(query, str):
        return None
    text = " ".join(query.split())
    if not MIN_QUERY <= len(text) <= MAX_QUERY or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    return text


def _number(value, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if low <= value <= high else None


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())[:MAX_NAME]
    return text or None


def _parse(body: object) -> list[dict]:
    results = body.get("results") if isinstance(body, dict) else None
    if results is None:
        return []  # Open-Meteo leaves "results" out when nothing matches
    if not isinstance(results, list):
        raise GeocodeUnavailable("unexpected answer")
    places = []
    for item in results:
        if not isinstance(item, dict):
            continue
        name, latitude, longitude = _text(item.get("name")), _number(item.get("latitude"), -90, 90), _number(item.get("longitude"), -180, 180)
        if name is None or latitude is None or longitude is None:
            continue
        places.append({"name": name, "admin1": _text(item.get("admin1")), "country": _text(item.get("country")),
                       "latitude": latitude, "longitude": longitude})
        if len(places) == MAX_RESULTS:
            break
    return places


def search(query: str, clock: Callable[[], float] = time.monotonic) -> list[dict]:
    """Up to MAX_RESULTS places for a query: [{name, admin1, country, latitude, longitude}]. ValueError for an unusable
    query (see normalize); GeocodeUnavailable when the service failed."""
    text = normalize(query)
    if text is None:
        raise ValueError("invalid query")
    key = text.casefold()
    now = clock()
    with _lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < CACHE_TTL_S:
            _cache.move_to_end(key)
            return [dict(place) for place in hit[1]]
    try:
        response = requests.get(
            GEOCODE_URL,
            params={"name": text, "count": MAX_RESULTS, "language": "en", "format": "json"},
            timeout=TIMEOUT_S,
        )
    except Exception as exc:
        logger.warning("geocode failed: %s", type(exc).__name__)  # the exception text can hold the URL, so only its type
        raise GeocodeUnavailable(f"request failed: {type(exc).__name__}") from exc
    if response.status_code != 200:
        logger.warning("geocode failed: HTTP %s", response.status_code)
        raise GeocodeUnavailable(f"HTTP {response.status_code}")
    try:
        body = response.json()
    except Exception as exc:
        logger.warning("geocode failed: invalid JSON")
        raise GeocodeUnavailable("invalid JSON") from exc
    places = _parse(body)
    with _lock:
        _cache[key] = (now, places)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return [dict(place) for place in places]
