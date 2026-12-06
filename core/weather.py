"""Weather sources for the V2 backend: a METAR station (KBOS by default) with an Open-Meteo fallback.

Ported from main.py (fetch_external_data, _decode_metar_condition) and
modules/weather_module.py (WMO_WEATHER_CODES). Stdlib + requests only.
"""

import logging
import math
import re

import requests

from core.errors import SourceUnavailable

logger = logging.getLogger(__name__)

DEFAULT_LOCATION = {"name": "Boston, MA", "latitude": 42.37, "longitude": -71.11, "station": "KBOS"}
METAR_URL = "https://aviationweather.gov/api/data/metar?ids=KBOS&format=json"  # the default location's URLs (see metar_url)
OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=42.37&longitude=-71.11"
    "&current_weather=true&temperature_unit=fahrenheit&windspeed_unit=mph"
)
STATION_INFO_URL = "https://aviationweather.gov/api/data/stationinfo"
STATION_RADIUS_KM = 30.0
STATION_TIMEOUT_S = 5
EARTH_RADIUS_KM = 6371.0
_ICAO = re.compile(r"^[A-Z0-9]{4}$")
METAR_TIMEOUT_S = 5
OPEN_METEO_TIMEOUT_S = 8
KNOTS_TO_MPH = 1.15078
SOURCE_METAR = "KBOS_METAR"
SOURCE_OPEN_METEO = "OPEN_METEO"

WMO_WEATHER_CODES: dict[int, str] = {
    0: "☀️ CLEAR SKY",
    1: "🌤️ MAINLY CLEAR",
    2: "⛅ PARTLY CLOUDY",
    3: "☁️ OVERCAST",
    45: "🌫️ FOG",
    48: "🌫️ RIME FOG",
    51: "🌦️ LIGHT DRIZZLE",
    53: "🌧️ MODERATE DRIZZLE",
    55: "🌧️ DENSE DRIZZLE",
    56: "🌧️ LIGHT FREEZING DRIZZLE",
    57: "🌧️ DENSE FREEZING DRIZZLE",
    61: "🌧️ SLIGHT RAIN",
    63: "🌧️ MODERATE RAIN",
    65: "🌧️ HEAVY RAIN",
    66: "🌧️ LIGHT FREEZING RAIN",
    67: "🌧️ HEAVY FREEZING RAIN",
    71: "🌨️ SLIGHT SNOW FALL",
    73: "🌨️ MODERATE SNOW FALL",
    75: "❄️ HEAVY SNOW FALL",
    77: "❄️ SNOW GRAINS",
    80: "🌦️ SLIGHT RAIN SHOWERS",
    81: "🌧️ MODERATE RAIN SHOWERS",
    82: "⛈️ VIOLENT RAIN SHOWERS",
    85: "🌨️ SLIGHT SNOW SHOWERS",
    86: "❄️ HEAVY SNOW SHOWERS",
    95: "⚡ THUNDERSTORM",
    96: "⛈️ THUNDERSTORM W/ HAIL",
    99: "⛈️ HEAVY THUNDERSTORM W/ HAIL",
}


class WeatherUnavailable(SourceUnavailable):
    """Raised when every weather source failed. str(exc) explains why."""


def decode_metar_condition(wx_str: str | None, cover: str | None) -> str:
    """Decode METAR present-weather and cloud-cover codes into an emoji-prefixed label."""
    wx = (wx_str or "").upper()
    cov = (cover or "").upper()

    if "TS" in wx:
        return "⛈️ THUNDERSTORM W/ HAIL" if "GR" in wx else "⚡ THUNDERSTORM"
    if "+RA" in wx or "HVY RA" in wx:
        return "🌧️ HEAVY RAIN"
    if "-RA" in wx or "LT RA" in wx:
        return "🌦️ LIGHT RAIN"
    if "RA" in wx:
        return "🌧️ RAIN"
    if "DZ" in wx:
        return "🌧️ DENSE DRIZZLE" if "+DZ" in wx else "🌦️ DRIZZLE"
    if "+SN" in wx:
        return "❄️ HEAVY SNOW"
    if "-SN" in wx:
        return "🌨️ LIGHT SNOW"
    if "SN" in wx:
        return "🌨️ SNOW"
    if "FG" in wx:
        return "🌫️ FOG"
    if "BR" in wx or "HZ" in wx:
        return "🌫️ MIST"
    if cov in ("CLR", "SKC"):
        return "☀️ CLEAR SKY"
    if cov == "FEW":
        return "🌤️ MAINLY CLEAR"
    if cov == "SCT":
        return "⛅ PARTLY CLOUDY"
    if cov == "BKN":
        return "⛅ MOSTLY CLOUDY"
    if cov == "OVC":
        return "☁️ OVERCAST"
    return "☁️ OVERCAST"


def wmo_condition(code: int | None) -> str:
    """Map a WMO weather code to a label; unknown codes use V1's fallback string."""
    if code is None:
        return "CONDITION UNKNOWN"
    return WMO_WEATHER_CODES.get(code, f"CONDITION CODE {code}")


def _to_finite_float(value) -> float | None:
    """Coerce a JSON value to a finite float, or None.

    bool is rejected (float(True) would be 1.0). Numeric strings are accepted
    ("10" -> 10.0), as V1 did.
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _to_weather_code(value) -> tuple[int | None, bool]:
    """Coerce a JSON value to a WMO code. Returns (code, ok).

    None counts as "absent" (ok, no code). An int, or a float with an integer
    value, is accepted; anything else (bool, str, fractional or non-finite
    float, ...) is not ok.
    """
    if value is None:
        return None, True
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return value, True
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value), True
    return None, False


def _failure(label: str, reason: str) -> tuple[None, str]:
    """Log a source failure at WARNING; returns (None, reason) for the caller to hand back."""
    logger.warning("%s unavailable: %s", label, reason)
    return None, reason


def _get_json(url: str, timeout: int) -> tuple[object, str | None]:
    """GET a URL. Returns (parsed_json, None) or (None, reason)."""
    try:
        resp = requests.get(url, timeout=timeout)
    except Exception as exc:
        return None, f"request failed: {type(exc).__name__}"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    try:
        return resp.json(), None
    except Exception:
        return None, "invalid JSON"


def metar_url(station: str) -> str:
    """The METAR URL for an ICAO station code (4 upper-case letters or digits: it goes into the URL as is)."""
    if not _ICAO.fullmatch(station):
        raise ValueError("invalid station")
    return f"https://aviationweather.gov/api/data/metar?ids={station}&format=json"


def open_meteo_url(latitude: float, longitude: float) -> str:
    """The Open-Meteo URL for a place. The numbers are formatted by float(), so nothing else can get into the URL."""
    return (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={float(latitude)}&longitude={float(longitude)}"
        "&current_weather=true&temperature_unit=fahrenheit&windspeed_unit=mph"
    )


def _fetch_metar(station: str = "KBOS") -> tuple[dict | None, str | None]:
    """Fetch the latest METAR of a station. Returns (payload, None) or (None, reason)."""
    body, error = _get_json(metar_url(station), METAR_TIMEOUT_S)
    if error is not None:
        return _failure("METAR", error)
    if not isinstance(body, list) or not body:
        return _failure("METAR", "unexpected body (not a non-empty list)")

    ob = body[0]
    if not isinstance(ob, dict):
        return _failure("METAR", "first observation is not an object")

    raw_temp = ob.get("temp")
    if raw_temp is None:
        return _failure("METAR", "no temperature")
    temp_c = _to_finite_float(raw_temp)
    if temp_c is None:
        return _failure("METAR", "temperature is not a finite number")
    temperature = temp_c * 9 / 5 + 32
    if not math.isfinite(temperature):
        return _failure("METAR", "temperature is not a finite number")

    wspd_kt = _to_finite_float(ob.get("wspd"))
    windspeed = (wspd_kt or 0.0) * KNOTS_TO_MPH
    if not math.isfinite(windspeed):
        windspeed = 0.0

    # Only strings are decodable; anything else (number, list, ...) counts as absent.
    wx_string = ob.get("wxString")
    cover = ob.get("cover")
    return {
        "temperature": round(temperature, 1),
        "windspeed": round(windspeed, 1),
        "condition_text": decode_metar_condition(
            wx_string if isinstance(wx_string, str) else None,
            cover if isinstance(cover, str) else None,
        ),
        "weathercode": None,
        "source": SOURCE_METAR if station == "KBOS" else f"{station}_METAR",
    }, None


def _fetch_open_meteo(latitude: float = 42.37, longitude: float = -71.11) -> tuple[dict | None, str | None]:
    """Fetch current conditions from Open-Meteo. Returns (payload, None) or (None, reason)."""
    body, error = _get_json(open_meteo_url(latitude, longitude), OPEN_METEO_TIMEOUT_S)
    if error is not None:
        return _failure("Open-Meteo", error)
    if not isinstance(body, dict):
        return _failure("Open-Meteo", "unexpected body (not an object)")

    cw = body.get("current_weather")
    if not isinstance(cw, dict) or not cw:
        return _failure("Open-Meteo", "no current_weather")
    raw_temp = cw.get("temperature")
    if raw_temp is None:
        return _failure("Open-Meteo", "no temperature")
    temperature = _to_finite_float(raw_temp)
    if temperature is None:
        return _failure("Open-Meteo", "temperature is not a finite number")

    windspeed = _to_finite_float(cw.get("windspeed")) or 0.0

    # The weather code is optional: a bad one must not discard a good reading.
    code, code_ok = _to_weather_code(cw.get("weathercode"))
    if not code_ok:
        logger.warning("Open-Meteo weathercode %r is not a valid code; ignoring it", cw.get("weathercode"))

    return {
        "temperature": round(temperature, 1),
        "windspeed": round(windspeed, 1),
        "condition_text": wmo_condition(code),
        "weathercode": code,
        "source": SOURCE_OPEN_METEO,
    }, None


def fetch_metar(station: str = "KBOS") -> dict | None:
    """Fetch the latest METAR of a station. Returns the normalized payload, or None on any failure."""
    return _fetch_metar(station)[0]


def fetch_open_meteo(latitude: float = 42.37, longitude: float = -71.11) -> dict | None:
    """Fetch current conditions from Open-Meteo. Returns the normalized payload, or None on failure."""
    return _fetch_open_meteo(latitude, longitude)[0]


def _distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def find_station(latitude: float, longitude: float) -> str | None:
    """The ICAO code of the nearest METAR station within STATION_RADIUS_KM of a place, or None when there is none or the
    lookup failed (aviationweather.gov's station info API; nothing here raises, and the coordinates are never logged)."""
    lat_span = STATION_RADIUS_KM / 111.0
    cos_lat = max(math.cos(math.radians(latitude)), 0.01)
    lon_span = min(STATION_RADIUS_KM / (111.0 * cos_lat), 180.0)
    box = (max(latitude - lat_span, -90.0), longitude - lon_span, min(latitude + lat_span, 90.0), longitude + lon_span)
    box = (box[0], max(box[1], -180.0), box[2], min(box[3], 180.0))
    url = f"{STATION_INFO_URL}?bbox={box[0]:.4f},{box[1]:.4f},{box[2]:.4f},{box[3]:.4f}&format=json"
    body, error = _get_json(url, STATION_TIMEOUT_S)
    if error is not None:
        logger.warning("station lookup failed: %s", error)
        return None
    if not isinstance(body, list):
        logger.warning("station lookup failed: unexpected body")
        return None
    best: tuple[float, str] | None = None
    for item in body:
        if not isinstance(item, dict):
            continue
        code, lat, lon = item.get("icaoId"), _to_finite_float(item.get("lat")), _to_finite_float(item.get("lon"))
        if not isinstance(code, str) or not _ICAO.fullmatch(code) or lat is None or lon is None:
            continue
        site_types = item.get("siteType")
        if isinstance(site_types, list) and "METAR" not in site_types:  # a station that reports no METAR is no use
            continue
        distance = _distance_km(latitude, longitude, lat, lon)
        if distance <= STATION_RADIUS_KM and (best is None or distance < best[0]):
            best = (distance, code)
    return best[1] if best is not None else None


def get_weather(location: dict | None = None) -> dict:
    """Return the weather payload for a location ({name, latitude, longitude, station}; default Boston), from the METAR
    station when one is set, falling back to Open-Meteo. The payload carries the location's name.

    Raises WeatherUnavailable when every source failed; the message says why for each.
    """
    place = DEFAULT_LOCATION if location is None else location
    station = place.get("station")
    metar_reason = "no station"
    if station:
        payload, metar_reason = _fetch_metar(station)
        if payload is not None:
            return {**payload, "location_name": place["name"]}
    payload, meteo_reason = _fetch_open_meteo(place["latitude"], place["longitude"])
    if payload is not None:
        return {**payload, "location_name": place["name"]}
    raise WeatherUnavailable(f"METAR: {metar_reason}; Open-Meteo: {meteo_reason}")
