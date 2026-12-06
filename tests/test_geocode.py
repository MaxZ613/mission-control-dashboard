"""core.geocode (the place search behind the weather location) and the station lookup in core.weather. No network: requests.get
is replaced, and the conftest guard would stop a real call anyway."""

import logging
import logging.config

import pytest
import requests

from core import geocode as g
from core import weather as w


class Response:
    def __init__(self, status=200, body=None, json_exc=None):
        self.status_code, self._body, self._json_exc = status, body, json_exc

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._body


PARIS = {"name": "Paris", "admin1": "Île-de-France", "country": "France", "latitude": 48.85341, "longitude": 2.3488, "id": 1, "timezone": "x"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    g.clear_cache()
    yield
    g.clear_cache()


@pytest.fixture
def get(monkeypatch):
    class Fake:
        def __init__(self):
            self.calls = []
            self.answer = Response(200, {"results": [PARIS]})

        def __call__(self, url, params=None, timeout=None, **kwargs):
            self.calls.append((url, params, timeout))
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer

    fake = Fake()
    monkeypatch.setattr(g.requests, "get", fake)
    return fake


# --- normalize ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("query, expected", [("paris", "paris"), ("  new   york ", "new york"), ("ab", "ab"), ("x" * 100, "x" * 100), ("Zürich", "Zürich")])
def test_normalize_trims_and_collapses_spaces(query, expected):
    assert g.normalize(query) == expected


@pytest.mark.parametrize("query", ["", "a", "  a  ", " ", "x" * 101, "a\x00b", "a\x7fb", None, 5, b"paris", ["paris"], "a    "])
def test_normalize_refuses_what_is_not_a_usable_query(query):
    assert g.normalize(query) is None


# --- search: the request -------------------------------------------------------------------------------------------------

def test_search_calls_the_fixed_host_with_the_query_as_a_parameter(get):
    g.search("São Paulo & more=1#frag")
    (url, params, timeout), = get.calls
    assert url == "https://geocoding-api.open-meteo.com/v1/search"  # the host never comes from the caller
    assert params == {"name": "São Paulo & more=1#frag", "count": 8, "language": "en", "format": "json"}  # requests URL-encodes it
    assert timeout == g.TIMEOUT_S == 5


def test_the_encoding_really_puts_one_name_parameter_in_the_url():
    prepared = requests.Request("GET", g.GEOCODE_URL, params={"name": "a&b=c#d e", "count": 8}).prepare()
    assert prepared.url == "https://geocoding-api.open-meteo.com/v1/search?name=a%26b%3Dc%23d+e&count=8"


@pytest.mark.parametrize("query", ["", "a", "x" * 101])
def test_an_unusable_query_is_a_value_error_and_no_call(get, query):
    with pytest.raises(ValueError):
        g.search(query)
    assert get.calls == []


# --- search: the answer ----------------------------------------------------------------------------------------------------

def test_search_returns_only_the_wanted_fields_with_floats(get):
    assert g.search("paris") == [{"name": "Paris", "admin1": "Île-de-France", "country": "France", "latitude": 48.85341, "longitude": 2.3488}]


def test_a_place_may_lack_region_and_country(get):
    get.answer = Response(200, {"results": [{"name": "Nowhere", "latitude": 1, "longitude": 2}]})
    assert g.search("nowhere") == [{"name": "Nowhere", "admin1": None, "country": None, "latitude": 1.0, "longitude": 2.0}]


def test_no_results_key_is_an_empty_list(get):
    get.answer = Response(200, {"generationtime_ms": 0.5})
    assert g.search("zzzzzz") == []


def test_at_most_eight_places_and_bad_items_are_skipped(get):
    good = [{"name": f"P{n}", "latitude": n, "longitude": n} for n in range(12)]
    bad = [None, 5, {}, {"name": "x"}, {"name": "x", "latitude": 91, "longitude": 0}, {"name": "x", "latitude": 0, "longitude": 181},
           {"name": "", "latitude": 0, "longitude": 0}, {"name": "x", "latitude": float("nan"), "longitude": 0},
           {"name": "x", "latitude": True, "longitude": 0}, {"name": "x", "latitude": "1", "longitude": 0}, {"name": 5, "latitude": 0, "longitude": 0}]
    get.answer = Response(200, {"results": bad + good})
    assert [place["name"] for place in g.search("many")] == [f"P{n}" for n in range(8)]


def test_long_and_untidy_text_is_cut_and_tidied(get):
    get.answer = Response(200, {"results": [{"name": "  A   B " + "x" * 200, "admin1": "  ", "country": "C", "latitude": 0, "longitude": 0}]})
    place, = g.search("untidy")
    assert place["name"].startswith("A B x") and len(place["name"]) == g.MAX_NAME and place["admin1"] is None


def test_a_results_value_that_is_not_a_list_is_unavailable(get):
    get.answer = Response(200, {"results": "x"})
    with pytest.raises(g.GeocodeUnavailable):
        g.search("wrong")


@pytest.mark.parametrize("body", [["a", "list"], "text", None, 5])
def test_a_body_that_is_not_an_object_is_nothing_found(get, body):
    get.answer = Response(200, body)
    assert g.search("wrong") == []


# --- search: failures ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "answer, reason",
    [
        (Response(500), "HTTP 500"), (Response(429), "HTTP 429"),
        (Response(200, json_exc=ValueError("secret-query")), "invalid JSON"),
        (requests.ConnectionError("https://x/?name=secret-query"), "request failed: ConnectionError"),
        (requests.Timeout("secret-query"), "request failed: Timeout"),
        (RuntimeError("secret-query"), "request failed: RuntimeError"),
    ],
)
def test_failures_are_geocode_unavailable_with_a_short_reason_and_never_the_query(get, caplog, answer, reason):
    get.answer = answer
    with caplog.at_level(logging.DEBUG), pytest.raises(g.GeocodeUnavailable) as raised:
        g.search("secret-query")
    assert str(raised.value) == reason and "secret-query" not in caplog.text and caplog.records


def test_a_failure_is_not_cached(get):
    get.answer = Response(500)
    with pytest.raises(g.GeocodeUnavailable):
        g.search("paris")
    get.answer = Response(200, {"results": [PARIS]})
    assert g.search("paris")[0]["name"] == "Paris" and len(get.calls) == 2


def test_a_successful_search_is_never_logged(get, caplog):
    with caplog.at_level(logging.DEBUG):
        g.search("secret-query")
    assert "secret-query" not in caplog.text


# --- search: the cache -----------------------------------------------------------------------------------------------------

def test_the_same_query_is_answered_from_the_cache_case_and_spacing_insensitively(get):
    g.search("New York", clock=lambda: 100.0)
    g.search("  new   york", clock=lambda: 101.0)
    assert len(get.calls) == 1


def test_the_cache_expires(get):
    g.search("paris", clock=lambda: 0.0)
    g.search("paris", clock=lambda: g.CACHE_TTL_S - 1)
    assert len(get.calls) == 1
    g.search("paris", clock=lambda: g.CACHE_TTL_S + 1)
    assert len(get.calls) == 2


def test_an_empty_answer_is_cached_too(get):
    get.answer = Response(200, {})
    g.search("nothing")
    g.search("nothing")
    assert len(get.calls) == 1


def test_the_cache_is_bounded_and_forgets_the_least_recently_used(get):
    for n in range(g.CACHE_SIZE):
        g.search(f"place {n}", clock=lambda: 0.0)
    g.search("place 0", clock=lambda: 0.0)  # used again: now the newest
    g.search("one more", clock=lambda: 0.0)
    assert len(g._cache) == g.CACHE_SIZE
    calls = len(get.calls)
    g.search("place 0", clock=lambda: 0.0)  # still cached
    assert len(get.calls) == calls
    g.search("place 1", clock=lambda: 0.0)  # the oldest was dropped
    assert len(get.calls) == calls + 1


def test_a_cached_answer_cannot_be_changed_by_a_caller(get):
    first = g.search("paris")
    first[0]["name"] = "changed"
    first.append({"x": 1})
    second = g.search("paris")  # a cache hit
    second[0]["name"] = "changed again"
    second.append({"x": 2})
    assert g.search("paris")[0]["name"] == "Paris" and len(g.search("paris")) == 1


# --- the access log filter ---------------------------------------------------------------------------------------------------

def record(path):
    return logging.LogRecord("uvicorn.access", logging.INFO, "x", 1, '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:5", "GET", path, "1.1", 200), None)


@pytest.mark.parametrize(
    "path, shown",
    [
        ("/api/geocode?q=private-town", "/api/geocode?q=<hidden>"),
        ("/api/geocode/?q=private-town&x=1", "/api/geocode/?q=<hidden>"),
        ("/api/geocode", "/api/geocode"),
        ("/api/weather?q=keep", "/api/weather?q=keep"),
        ("/api/geocode-other?q=keep", "/api/geocode-other?q=keep"),
    ],
)
def test_the_access_log_hides_the_geocode_query_only(path, shown):
    entry = record(path)
    assert g.RedactAccessLog().filter(entry) is True
    assert entry.args[2] == shown and "private-town" not in entry.getMessage()


def test_the_filter_ignores_records_of_another_shape():
    entry = logging.LogRecord("x", logging.INFO, "x", 1, "plain %s", ("/api/geocode?q=a",), None)
    assert g.RedactAccessLog().filter(entry) is True and entry.args == ("/api/geocode?q=a",)
    other = logging.LogRecord("x", logging.INFO, "x", 1, "plain", None, None)
    assert g.RedactAccessLog().filter(other) is True


def test_the_servers_log_config_installs_the_filter_on_the_access_handler():
    import server

    config = server.log_config()
    assert config["handlers"]["access"]["filters"] == ["redact_geocode"]
    logging.config.dictConfig(config)  # the "()" name must import
    try:
        handler_filters = logging.getLogger("uvicorn.access").handlers[0].filters
        assert any(isinstance(f, g.RedactAccessLog) for f in handler_filters)
    finally:
        logging.config.dictConfig({"version": 1, "disable_existing_loggers": False})


# --- the station lookup -----------------------------------------------------------------------------------------------------

def station(code="KBOS", lat=42.36, lon=-71.01, **extra):
    return {"icaoId": code, "lat": lat, "lon": lon, "siteType": ["METAR", "TAF"], **extra}


@pytest.fixture
def stations(monkeypatch):
    class Fake:
        def __init__(self):
            self.urls = []
            self.answer = ([station()], None)

        def __call__(self, url, timeout):
            self.urls.append((url, timeout))
            return self.answer

    fake = Fake()
    monkeypatch.setattr(w, "_get_json", fake)
    return fake


def test_find_station_returns_the_nearest_within_thirty_kilometres(stations):
    stations.answer = ([station("KFAR", 42.50, -71.11), station("KNER", 42.38, -71.10), station("KBOS", 42.36, -71.01)], None)
    assert w.find_station(42.37, -71.11) == "KNER"


def test_the_request_is_the_fixed_host_with_a_box_around_the_place_and_a_timeout(stations):
    w.find_station(42.37, -71.11)
    (url, timeout), = stations.urls
    assert url.startswith("https://aviationweather.gov/api/data/stationinfo?bbox=") and url.endswith("&format=json") and timeout == 5
    south, west, north, east = (float(v) for v in url.split("bbox=")[1].split("&")[0].split(","))
    assert south < 42.37 - 0.2 < 42.37 + 0.2 < north and west < -71.11 < east
    assert 0.5 < north - south < 0.6 and 0.6 < east - west < 0.9  # about 60 km tall; wider in degrees of longitude


@pytest.mark.parametrize("lat, lon", [(89.9, 0.0), (-89.9, 179.9), (0.0, -179.9), (90.0, 180.0), (-90.0, -180.0)])
def test_the_box_stays_inside_the_world_at_the_edges(stations, lat, lon):
    w.find_station(lat, lon)
    south, west, north, east = (float(v) for v in stations.urls[0][0].split("bbox=")[1].split("&")[0].split(","))
    assert -90 <= south <= north <= 90 and -180 <= west <= east <= 180


def test_a_station_beyond_thirty_kilometres_is_no_station(stations):
    stations.answer = ([station("KFAR", 42.37 + 31 / 111.0, -71.11)], None)
    assert w.find_station(42.37, -71.11) is None
    stations.answer = ([station("KNER", 42.37 + 29 / 111.0, -71.11)], None)
    assert w.find_station(42.37, -71.11) == "KNER"


def test_a_station_without_metar_is_skipped_but_one_with_no_site_types_counts(stations):
    stations.answer = ([station("KTAF", 42.371, -71.11, siteType=["TAF"]), station("KOLD", 42.38, -71.11, siteType=None)], None)
    assert w.find_station(42.37, -71.11) == "KOLD"
    stations.answer = ([station("KTAF", 42.371, -71.11, siteType=["TAF"])], None)
    assert w.find_station(42.37, -71.11) is None


@pytest.mark.parametrize(
    "bad",
    [None, 5, "x", {}, {"icaoId": "KBOS"}, {"icaoId": "kbos", "lat": 42.37, "lon": -71.11}, {"icaoId": "KBO", "lat": 42.37, "lon": -71.11},
     {"icaoId": 5, "lat": 42.37, "lon": -71.11}, {"icaoId": "KBOS", "lat": "x", "lon": -71.11}, {"icaoId": "KBOS", "lat": float("nan"), "lon": 1},
     {"icaoId": "KB\nS", "lat": 42.37, "lon": -71.11}],
)
def test_malformed_items_are_skipped(stations, bad):
    stations.answer = ([bad], None)
    assert w.find_station(42.37, -71.11) is None


def test_numeric_strings_are_accepted_as_coordinates(stations):
    stations.answer = ([station("KSTR", "42.371", "-71.11")], None)
    assert w.find_station(42.37, -71.11) == "KSTR"


@pytest.mark.parametrize("answer", [(None, "HTTP 500"), (None, "request failed: Timeout"), ({"not": "a list"}, None), ("text", None), (None, None)])
def test_a_failed_lookup_is_none_and_never_raises(stations, caplog, answer):
    stations.answer = answer
    with caplog.at_level(logging.DEBUG):
        assert w.find_station(42.37, -71.11) is None
    assert "42.37" not in caplog.text and "71.11" not in caplog.text


def test_an_empty_list_is_none(stations):
    stations.answer = ([], None)
    assert w.find_station(42.37, -71.11) is None


def test_distance_km_known_values():
    assert w._distance_km(42.37, -71.11, 42.37, -71.11) == 0
    assert w._distance_km(0, 0, 0, 1) == pytest.approx(111.19, abs=0.1)
    assert w._distance_km(48.85, 2.35, 51.5, -0.12) == pytest.approx(341, abs=3)  # Paris to London


# --- get_weather with a location ----------------------------------------------------------------------------------------------

def metar_body(temp=10.0):
    return [{"temp": temp, "wspd": 10, "wxString": "", "cover": "CLR"}]


def meteo_body():
    return {"current_weather": {"temperature": 61.0, "windspeed": 5.0, "weathercode": 1}}


@pytest.fixture
def routed(monkeypatch):
    class Fake:
        def __init__(self):
            self.urls = []
            self.metar = (metar_body(), None)
            self.meteo = (meteo_body(), None)

        def __call__(self, url, timeout):
            self.urls.append(url)
            return self.metar if "metar" in url else self.meteo

    fake = Fake()
    monkeypatch.setattr(w, "_get_json", fake)
    return fake


PARIS_LOCATION = {"name": "Paris, France", "latitude": 48.85, "longitude": 2.35, "station": "LFPG"}


def test_the_default_location_is_boston_and_uses_the_original_urls(routed):
    result = w.get_weather()
    assert routed.urls == [w.METAR_URL] and result["source"] == "KBOS_METAR" and result["location_name"] == "Boston, MA"


def test_a_location_with_a_station_reads_that_stations_metar_and_names_the_place(routed):
    result = w.get_weather(PARIS_LOCATION)
    assert routed.urls == ["https://aviationweather.gov/api/data/metar?ids=LFPG&format=json"]
    assert result["source"] == "LFPG_METAR" and result["location_name"] == "Paris, France" and result["temperature"] == 50.0


def test_a_location_without_a_station_skips_metar_and_uses_its_coordinates(routed):
    result = w.get_weather({**PARIS_LOCATION, "station": None})
    assert routed.urls == [w.open_meteo_url(48.85, 2.35)] and "latitude=48.85&longitude=2.35" in routed.urls[0]
    assert result["source"] == "OPEN_METEO" and result["location_name"] == "Paris, France"


def test_a_failing_station_falls_back_to_open_meteo_at_the_location(routed):
    routed.metar = (None, "HTTP 500")
    result = w.get_weather(PARIS_LOCATION)
    assert len(routed.urls) == 2 and "latitude=48.85" in routed.urls[1]
    assert result["source"] == "OPEN_METEO" and result["location_name"] == "Paris, France"


def test_every_source_failing_names_both_reasons(routed):
    routed.metar, routed.meteo = (None, "HTTP 500"), (None, "invalid JSON")
    with pytest.raises(w.WeatherUnavailable, match="^METAR: HTTP 500; Open-Meteo: invalid JSON$"):
        w.get_weather(PARIS_LOCATION)
    with pytest.raises(w.WeatherUnavailable, match="^METAR: no station; Open-Meteo: invalid JSON$"):
        w.get_weather({**PARIS_LOCATION, "station": None})


def test_the_default_location_equals_the_old_constants():
    assert w.open_meteo_url(42.37, -71.11) == w.OPEN_METEO_URL and w.metar_url("KBOS") == w.METAR_URL


@pytest.mark.parametrize("station_code", ["kbos", "KBO", "KBOSX", "KB S", "KB&S", "KBOS&x=1", "", "K/OS"])
def test_a_bad_station_cannot_get_into_the_url(station_code):
    with pytest.raises(ValueError):
        w.metar_url(station_code)


def test_open_meteo_url_formats_numbers_only():
    assert w.open_meteo_url(1, 2) == w.open_meteo_url(1.0, 2.0)
    with pytest.raises((TypeError, ValueError)):
        w.open_meteo_url("1&x=2", 2)
