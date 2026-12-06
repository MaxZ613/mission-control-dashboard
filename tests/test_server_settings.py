"""The widget settings routes (GET and PUT /api/widget-settings, GET /api/geocode), the settings-aware symbol route, and how
the finance and weather fetchers use the settings. Every settings file is under tmp_path."""

import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient
from helpers import WEATHER_OK, Script, finance_result, make_app

import server
from core.finance import TickerUnavailable
from core.geocode import GeocodeUnavailable
from core.widget_settings import defaults

TAURI = "http://tauri.localhost"
ORIGIN = {"Origin": TAURI}
PARIS = {"name": "Paris, Île-de-France, France", "latitude": 48.85, "longitude": 2.35}


class FinanceFake:
    """A finance fetcher that takes the settings and records what it was given."""

    def __init__(self):
        self.seen = []

    def __call__(self, value):
        self.seen.append(value)
        return {"tickers": {s: ticker(s, 100.0 + n) for n, s in enumerate(value["symbols"])}, "errors": {}}


def ticker(symbol, price=100.0):
    return {"symbol": symbol, "name": symbol, "price": price, "prev_close": price - 1, "change": 1.0, "change_pct": 1.0, "history": [price - 1, price],
            "history_times": [1_794_493_500, 1_794_493_800], "history_period": "1d", "session_high": price, "session_low": price - 1}


class WeatherFake:
    def __init__(self):
        self.seen = []

    def __call__(self, value):
        self.seen.append(value)
        return {**WEATHER_OK, "location_name": value["location"]["name"]}


@pytest.fixture
def path(tmp_path):
    return tmp_path / "dashboard-settings.json"


def app_with(path, **kwargs):
    kwargs.setdefault("finance", FinanceFake())
    kwargs.setdefault("weather", WeatherFake())
    return make_app(settings_path=path, **kwargs)


def put(client, widget, body, headers=ORIGIN):
    return client.put(f"/api/widget-settings/{widget}", content=body if isinstance(body, (bytes, str)) else json.dumps(body), headers=headers)


# --- GET ----------------------------------------------------------------------------------------------------------------

def test_get_returns_every_widgets_settings_and_its_defaults(path):
    with TestClient(app_with(path)) as client:
        response = client.get("/api/widget-settings")
    assert response.status_code == 200
    assert response.json() == {"settings": defaults(), "defaults": defaults()}


def test_get_needs_no_origin_but_a_foreign_one_is_refused_by_the_guard(path):
    with TestClient(app_with(path)) as client:
        assert client.get("/api/widget-settings").status_code == 200
        refused = client.get("/api/widget-settings", headers={"Origin": "http://evil.example"})
    assert refused.status_code == 403


def test_get_shows_a_saved_value_next_to_the_unchanged_default(path):
    with TestClient(app_with(path)) as client:
        put(client, "markets", {"symbols": ["aapl"]})
        body = client.get("/api/widget-settings").json()
    assert body["settings"]["markets"] == {"symbols": ["AAPL"]} and body["defaults"]["markets"] == defaults()["markets"]


# --- PUT: the Origin rule and the errors ------------------------------------------------------------------------------

def test_a_put_without_an_origin_is_403_and_changes_nothing(path):
    with TestClient(app_with(path)) as client:
        response = put(client, "markets", {"symbols": ["AAPL"]}, headers={})
        after = client.get("/api/widget-settings").json()["settings"]
    assert response.status_code == 403 and response.json() == {"detail": {"message": "origin required", "error": "no origin"}}
    assert after == defaults() and not path.exists()


@pytest.mark.parametrize("origin", ["http://evil.example", "null", "http://tauri.localhost/", "HTTP://TAURI.LOCALHOST", ""])
def test_a_put_with_another_origin_is_403(path, origin):
    with TestClient(app_with(path)) as client:
        response = put(client, "markets", {"symbols": ["AAPL"]}, headers={"Origin": origin})
    assert response.status_code == 403 and not path.exists()


def test_a_put_with_two_origin_headers_is_403(path):
    with TestClient(app_with(path)) as client:
        response = client.put("/api/widget-settings/markets", content=b'{"symbols":["AAPL"]}',
                              headers=[("Origin", TAURI), ("Origin", TAURI)])
    assert response.status_code == 403 and not path.exists()


def test_the_route_requires_an_origin_even_without_the_middleware(path):
    app = app_with(path)
    app.user_middleware.clear()
    app.middleware_stack = None
    with TestClient(app) as client:
        response = put(client, "markets", {"symbols": ["AAPL"]}, headers={})
    assert response.status_code == 403


@pytest.mark.parametrize("widget", ["nope", "system", "MARKETS", "deadlines"])
def test_an_unknown_widget_is_404(path, widget):
    with TestClient(app_with(path)) as client:
        response = client.put(f"/api/widget-settings/{widget}", content=b"{}", headers=ORIGIN)
    assert response.status_code == 404 and response.json() == {"detail": {"message": "unknown widget", "error": None}}


@pytest.mark.parametrize(
    "widget, body, error",
    [
        ("markets", {"symbols": []}, "invalid symbols"),
        ("markets", {"symbols": ["A B"]}, "invalid symbols"),
        ("markets", {"symbols": [f"S{n}" for n in range(9)]}, "invalid symbols"),
        ("markets", {}, "invalid symbols"),
        ("markets", {"symbols": ["AAPL"], "extra": 1}, "invalid extra"),
        ("markets", [], "invalid body"),
        ("weather", {"location": {**PARIS, "latitude": 91}}, "invalid location.latitude"),
        ("weather", {"location": {**PARIS, "name": ""}}, "invalid location.name"),
        ("weather", {"location": {**PARIS, "station": "bad"}}, "invalid location.station"),
        ("weather", {"location": {**PARIS, "x-y": 1}}, "invalid location"),
        ("weather", {}, "invalid location"),
    ],
)
def test_an_invalid_body_is_422_with_the_field_name_only_and_nothing_changes(path, widget, body, error):
    app = app_with(path)
    with TestClient(app) as client:
        client.post("/api/finance/refresh")
        before = client.get("/api/finance").json()
        response = put(client, widget, body)
        after = client.get("/api/finance").json()
        settings = client.get("/api/widget-settings").json()["settings"]
    assert response.status_code == 422 and response.json() == {"detail": {"message": "invalid settings", "error": error}}
    assert after == before and settings == defaults() and not path.exists()


@pytest.mark.parametrize("raw", [b"", b"not json", b"\xff\xfe", b"{", b"nul"])
def test_a_body_that_is_not_json_is_422_invalid_body(path, raw):
    with TestClient(app_with(path)) as client:
        response = put(client, "markets", raw)
    assert response.status_code == 422 and response.json()["detail"]["error"] == "invalid body" and not path.exists()


def test_a_huge_body_is_422_without_being_parsed(path):
    huge = json.dumps({"symbols": ["AAPL"], "pad": "x" * server.MAX_SETTINGS_BODY})
    with TestClient(app_with(path)) as client:
        response = put(client, "markets", huge)
    assert response.status_code == 422 and response.json()["detail"]["error"] == "too large"


def test_a_value_in_a_rejected_body_is_never_echoed(path):
    secret = "Se" "cret-Place-Name-12345"
    with TestClient(app_with(path)) as client:
        response = put(client, "weather", {"location": {"name": secret, "latitude": 999, "longitude": 1}})
    assert response.status_code == 422 and secret not in response.text and "999" not in response.text


def test_an_unwritable_file_is_503_and_the_cache_and_the_settings_stay_as_they_were(tmp_path):
    finance = FinanceFake()
    app = app_with(tmp_path / "missing-folder" / "dashboard-settings.json", finance=finance)
    with TestClient(app) as client:
        client.post("/api/finance/refresh")
        before = client.get("/api/finance").json()
        calls = len(finance.seen)
        response = put(client, "markets", {"symbols": ["AAPL"]})
        after = client.get("/api/finance").json()
        settings = client.get("/api/widget-settings").json()["settings"]
    assert response.status_code == 503 and response.json() == {"detail": {"message": "settings not writable", "error": "FileNotFoundError"}}
    assert after == before and settings == defaults() and len(finance.seen) == calls


# --- PUT: what it does ------------------------------------------------------------------------------------------------

def test_a_markets_put_saves_cleans_and_answers_with_the_saved_value(path):
    with TestClient(app_with(path)) as client:
        response = put(client, "markets", {"symbols": [" aapl ", "msft", "AAPL"]})
    assert response.status_code == 200 and response.json() == {"symbols": ["AAPL", "MSFT"]}
    assert json.loads(path.read_text(encoding="utf-8"))["widgets"]["markets"] == {"symbols": ["AAPL", "MSFT"]}


def test_a_markets_put_refreshes_finance_with_the_new_symbols_and_drops_the_old_ones(path):
    finance = FinanceFake()
    with TestClient(app_with(path, finance=finance)) as client:
        client.post("/api/finance/refresh")
        assert set(client.get("/api/finance").json()["tickers"]) == {"VOO", "SCHD"} and finance.seen[-1] == defaults()["markets"]
        put(client, "markets", {"symbols": ["MSFT", "AAPL"]})
        body = client.get("/api/finance").json()
    assert finance.seen[-1] == {"symbols": ["MSFT", "AAPL"]}
    assert list(body["tickers"]) == ["MSFT", "AAPL"] and body["unavailable"] == {} and body["stale"] is False


def test_the_cache_is_invalidated_before_the_refresh_so_a_failed_refresh_leaves_no_old_data(path):
    calls = []

    def fetch(value):
        calls.append(value)
        if len(calls) > 1:
            raise TickerUnavailable("down")
        return {"tickers": {s: ticker(s) for s in value["symbols"]}, "errors": {}}

    with TestClient(app_with(path, finance=fetch)) as client:
        client.post("/api/finance/refresh")
        assert client.get("/api/finance").status_code == 200
        response = put(client, "markets", {"symbols": ["AAPL"]})
        after = client.get("/api/finance")
    assert response.status_code == 200  # the settings were saved even though the fetch failed
    assert after.status_code == 503  # the old VOO / SCHD are gone, not shown for AAPL


def test_a_put_bumps_the_cache_version_so_streams_tell_their_clients(path):
    app = app_with(path)
    with TestClient(app) as client:
        client.post("/api/weather/refresh")
        before = app.state.cache.version("weather")
        put(client, "weather", {"location": PARIS})
    assert app.state.cache.version("weather") >= before + 2  # the invalidation and the new result


def test_a_put_before_the_first_fetch_still_works(path):
    with TestClient(app_with(path)) as client:
        assert put(client, "markets", {"symbols": ["AAPL"]}).status_code == 200
        assert list(client.get("/api/finance").json()["tickers"]) == ["AAPL"]


def test_the_put_answers_after_the_wait_if_the_refresh_is_slow(path, monkeypatch):
    monkeypatch.setattr(server, "SETTINGS_REFRESH_WAIT_S", 0.2)
    release = threading.Event()

    def slow(value):
        release.wait(5)
        return {"tickers": {s: ticker(s) for s in value["symbols"]}, "errors": {}}

    with TestClient(app_with(path, finance=slow)) as client:
        try:
            response = put(client, "markets", {"symbols": ["AAPL"]})
        finally:
            release.set()
    assert response.status_code == 200 and response.json() == {"symbols": ["AAPL"]}


def test_a_weather_put_uses_the_new_coordinates_and_the_nearest_station(path):
    weather, asked = WeatherFake(), []

    def finder(latitude, longitude):
        asked.append((latitude, longitude))
        return "LFPG"

    with TestClient(app_with(path, weather=weather, station_finder=finder)) as client:
        client.post("/api/weather/refresh")
        response = put(client, "weather", {"location": PARIS})
        body = client.get("/api/weather").json()
    assert response.status_code == 200 and response.json() == {"location": {**PARIS, "latitude": 48.85, "longitude": 2.35, "station": "LFPG"}}
    assert asked == [(48.85, 2.35)] and weather.seen[-1]["location"]["station"] == "LFPG"
    assert body["location_name"] == PARIS["name"]


@pytest.mark.parametrize("outcome", [None, RuntimeError("down")], ids=["no-station", "lookup-fails"])
def test_no_station_or_a_failed_lookup_means_open_meteo_only(path, outcome):
    def finder(latitude, longitude):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    with TestClient(app_with(path, station_finder=finder)) as client:
        response = put(client, "weather", {"location": {**PARIS, "station": "KBOS"}})
    assert response.status_code == 200 and response.json()["location"]["station"] is None  # what the client sent is not trusted
    assert json.loads(path.read_text(encoding="utf-8"))["widgets"]["weather"]["location"]["station"] is None


def test_the_same_coordinates_keep_the_station_without_a_lookup(path):
    asked = []

    def finder(latitude, longitude):
        asked.append(1)
        return "XXXX"

    with TestClient(app_with(path, station_finder=finder)) as client:
        response = put(client, "weather", {"location": {"name": "Home", "latitude": 42.37, "longitude": -71.11, "station": None}})
    assert response.json()["location"] == {"name": "Home", "latitude": 42.37, "longitude": -71.11, "station": "KBOS"} and asked == []


def test_a_weather_put_does_not_touch_finance_and_the_reverse(path):
    weather, finance = WeatherFake(), FinanceFake()
    with TestClient(app_with(path, weather=weather, finance=finance)) as client:
        client.post("/api/weather/refresh")
        client.post("/api/finance/refresh")
        w, f = len(weather.seen), len(finance.seen)
        put(client, "markets", {"symbols": ["AAPL"]})
        assert (len(weather.seen), len(finance.seen)) == (w, f + 1)
        put(client, "weather", {"location": PARIS})
        assert (len(weather.seen), len(finance.seen)) == (w + 1, f + 1)


def test_saved_settings_are_loaded_by_a_new_app(path):
    with TestClient(app_with(path)) as client:
        put(client, "markets", {"symbols": ["AAPL"]})
    finance = FinanceFake()
    with TestClient(app_with(path, finance=finance)) as client:
        client.post("/api/finance/refresh")
    assert finance.seen == [{"symbols": ["AAPL"]}]


def test_the_put_logs_the_widget_and_never_the_values(path, caplog):
    with caplog.at_level(logging.DEBUG), TestClient(app_with(path)) as client:
        put(client, "weather", {"location": {**PARIS, "name": "Hidden-Town"}})
        put(client, "markets", {"symbols": ["ZZZZ"]})
    assert "Hidden-Town" not in caplog.text and "ZZZZ" not in caplog.text and "48.85" not in caplog.text


def test_cors_allows_a_put_preflight_from_the_app_origin_and_nothing_else(path):
    with TestClient(app_with(path)) as client:
        ok = client.options("/api/widget-settings/markets", headers={
            "Origin": TAURI, "Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "content-type"})
        bad = client.options("/api/widget-settings/markets", headers={"Origin": TAURI, "Access-Control-Request-Method": "PATCH"})  # wi-b: DELETE is allowed now
    assert ok.status_code == 200 and "PUT" in ok.headers["access-control-allow-methods"]
    assert bad.status_code == 400


# --- how the fetchers use the settings --------------------------------------------------------------------------------

def test_the_default_fetchers_pass_the_stored_settings_to_the_real_functions(path, monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "get_weather", lambda location: seen.setdefault("weather", location) and {**WEATHER_OK, "location_name": "x"})
    monkeypatch.setattr(server, "get_finance", lambda symbols: seen.setdefault("finance", symbols) and finance_result({"VOO": 1.0}))
    app = server.create_app(settings_path=path, start_refresher=False, allowed_hosts={"testserver"}, geocoder=lambda q: [],
                            pipeline_log_path=path.parent / "no.log",
                            deadlines_path=path.parent / "no.txt", archive_path=path.parent / "no-a.txt",
                            system_fetcher=Script({"cpu_pct": 1.0}),
                            hn_fetcher=Script({"stories": []}), news_fetcher=Script({"headlines": [], "source": "x"}))
    with TestClient(app) as client:
        client.post("/api/weather/refresh")
        client.post("/api/finance/refresh")
    assert seen["weather"] == defaults()["weather"]["location"] and seen["finance"] == ["VOO", "SCHD"]


def test_a_zero_argument_fetcher_is_called_as_it_is(path):
    weather = Script(WEATHER_OK)
    with TestClient(app_with(path, weather=weather)) as client:
        assert client.post("/api/weather/refresh").status_code == 200
    assert weather.calls == 1


@pytest.mark.parametrize(
    "fetcher, takes",
    [
        (lambda: None, False), (lambda value: None, True), (lambda *args: None, True), (lambda value=None: None, True),
        (lambda **kwargs: None, False), (Script(), False), (print, True),
    ],
)
def test_accepts_settings(fetcher, takes):
    assert server._accepts_settings(fetcher) is takes


def test_a_fetch_whose_settings_changed_meanwhile_is_fetched_again_with_the_new_ones(path):
    from core.widget_settings import SettingsStore

    store = SettingsStore(path)
    seen = []

    def fetch(value):
        seen.append(value["symbols"])
        if len(seen) == 1:
            store.set("markets", {"symbols": ["AAPL"]})  # the user saves while the first fetch is running
        return {"tickers": {}, "errors": {}, "for": value["symbols"]}

    result = server._with_settings(store, "markets", fetch)()
    assert seen == [["VOO", "SCHD"], ["AAPL"]] and result["for"] == ["AAPL"]


def test_a_fetch_that_keeps_being_overtaken_gives_up_with_a_source_error(path):
    from core.errors import SourceUnavailable
    from core.widget_settings import SettingsStore

    store = SettingsStore(path)
    count = []

    def fetch(value):
        count.append(1)
        store.set("markets", {"symbols": [f"S{len(count)}"]})
        return {}

    with pytest.raises(SourceUnavailable):
        server._with_settings(store, "markets", fetch)()
    assert len(count) == server.SETTINGS_REFETCHES


# --- GET /api/finance/{symbol} for a symbol that is not in the settings ------------------------------------------------

class Lookups:
    def __init__(self, known=("AAPL",)):
        self.known, self.calls = set(known), []

    def __call__(self, symbol):
        self.calls.append(symbol)
        if symbol == "BOOM":
            raise RuntimeError("secret detail")
        if symbol not in self.known:
            raise TickerUnavailable("no data")
        return ticker(symbol, 190.0)


def test_a_symbol_outside_the_settings_is_looked_up_live(path):
    lookups = Lookups()
    with TestClient(app_with(path, ticker_fetcher=lookups)) as client:
        response = client.get("/api/finance/aapl")
    body = response.json()
    assert response.status_code == 200 and lookups.calls == ["AAPL"]
    assert (body["symbol"], body["price"], body["stale"], body["error"]) == ("AAPL", 190.0, False, None) and body["fetched_at"]


def test_an_unknown_symbol_is_404_and_a_failing_lookup_too(path, caplog):
    lookups = Lookups()
    with caplog.at_level(logging.DEBUG), TestClient(app_with(path, ticker_fetcher=lookups)) as client:
        missing = client.get("/api/finance/NOPE")
        failing = client.get("/api/finance/BOOM")
    assert missing.status_code == failing.status_code == 404
    assert missing.json() == {"detail": {"message": "unknown symbol: NOPE", "error": None}}
    assert "secret detail" not in failing.text


@pytest.mark.parametrize("symbol", ["A%20B", "ABCDEFGHIJKLM", "%C3%96", "x" * 300])
def test_a_symbol_that_cannot_be_valid_is_404_without_a_lookup_and_is_not_echoed(path, symbol):
    lookups = Lookups()
    with TestClient(app_with(path, ticker_fetcher=lookups)) as client:
        response = client.get(f"/api/finance/{symbol}")
    assert response.status_code == 404 and lookups.calls == [] and response.json()["detail"]["message"] == "unknown symbol"


def test_a_looked_up_symbol_and_a_miss_are_remembered_for_a_minute(path):
    lookups = Lookups()
    with TestClient(app_with(path, ticker_fetcher=lookups)) as client:
        for _ in range(3):
            client.get("/api/finance/AAPL")
            client.get("/api/finance/NOPE")
    assert lookups.calls == ["AAPL", "NOPE"]


def test_the_lookup_memory_is_bounded(path):
    lookups = Lookups(known=[f"S{n}" for n in range(200)])
    with TestClient(app_with(path, ticker_fetcher=lookups)) as client:
        for n in range(server.LOOKUP_SIZE + 10):
            client.get(f"/api/finance/S{n}")
        client.get("/api/finance/S0")  # the oldest was forgotten: it is fetched again
    assert lookups.calls.count("S0") == 2


def test_a_symbol_in_the_settings_is_answered_from_the_cache_not_looked_up(path):
    lookups = Lookups()
    with TestClient(app_with(path, ticker_fetcher=lookups)) as client:
        put(client, "markets", {"symbols": ["MSFT"]})
        in_cache = client.get("/api/finance/msft")
        old = client.get("/api/finance/VOO")  # no longer in the settings: looked up like any other symbol
    assert in_cache.status_code == 200 and in_cache.json()["symbol"] == "MSFT" and lookups.calls == ["VOO"]
    assert old.status_code == 404


def test_a_symbol_in_the_settings_that_failed_is_503_with_its_reason(path):
    def fetch(value):
        return {"tickers": {"SCHD": ticker("SCHD")}, "errors": {"VOO": "last_price invalid"}}

    with TestClient(app_with(path, finance=fetch)) as client:
        client.post("/api/finance/refresh")
        response = client.get("/api/finance/VOO")
    assert response.status_code == 503 and response.json()["detail"] == {"message": "VOO not available yet", "error": "last_price invalid"}


# --- GET /api/geocode ----------------------------------------------------------------------------------------------------

PLACES = [{"name": "Paris", "admin1": "Île-de-France", "country": "France", "latitude": 48.85, "longitude": 2.35}]


def test_geocode_returns_the_places(path):
    asked = []
    with TestClient(app_with(path, geocoder=lambda q: asked.append(q) or PLACES)) as client:
        response = client.get("/api/geocode", params={"q": "pari"})
    assert response.status_code == 200 and response.json() == PLACES and asked == ["pari"]


@pytest.mark.parametrize("query", ["", "a", " a ", "  ", "x" * 101, "bad\x01"])
def test_geocode_needs_two_to_a_hundred_characters(path, query):
    asked = []
    with TestClient(app_with(path, geocoder=lambda q: asked.append(q) or [])) as client:
        response = client.get("/api/geocode", params={"q": query})
    assert response.status_code == 422 and response.json() == {"detail": {"message": "invalid request", "error": "invalid query.q"}} and asked == []


def test_geocode_without_q_is_422(path):
    with TestClient(app_with(path)) as client:
        assert client.get("/api/geocode").status_code == 422


def test_geocode_failure_is_503_in_the_error_shape_and_the_query_is_not_in_it(path):
    def down(query):
        raise GeocodeUnavailable("HTTP 500")

    with TestClient(app_with(path, geocoder=down)) as client:
        response = client.get("/api/geocode", params={"q": "private-town"})
    assert response.status_code == 503 and response.json() == {"detail": {"message": "geocoding not available", "error": "HTTP 500"}}


def test_the_query_is_never_logged_by_the_route(path, caplog):
    with caplog.at_level(logging.DEBUG), TestClient(app_with(path, geocoder=lambda q: PLACES)) as client:
        client.get("/api/geocode", params={"q": "private-town"})
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.split(".")[0] in ("server", "core"))  # (httpx's own client log is not ours)
    assert "private-town" not in ours



def test_a_late_result_for_a_symbol_dropped_meanwhile_is_not_stored_and_the_old_ticker_is_pruned(path):
    app = app_with(path)
    with TestClient(app) as client:
        client.post("/api/finance/refresh")
        put(client, "markets", {"symbols": ["MSFT"]})
        cache = app.state.cache
        # a fetch that started under the old settings finishes now and stores VOO again
        server._store_finance(cache, "finance", {"tickers": {"VOO": ticker("VOO"), "MSFT": ticker("MSFT")}, "errors": {"SCHD": "x"}}, lambda: app.state.cache and __import__("helpers").T0, keep={"MSFT"})
        body = client.get("/api/finance").json()
    assert list(body["tickers"]) == ["MSFT"] and body["unavailable"] == {}
