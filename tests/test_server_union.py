"""Stage 2 G5 on the app: the union of the cards' settings (core/union.py) drives what is fetched, it is recomputed when the
layouts or the settings are saved, the weather payload is a per-place map that keeps the stage 1 shape at its top level, and
the caps are enforced here (not only in the UI). Every file is under tmp_path or in memory."""

import json
import logging
import threading
import time

import pytest
from fastapi.testclient import TestClient
from helpers import WEATHER_OK, Hang, Script, make_app, wait_until

import server
from core.errors import SourceUnavailable
from core.union import location_key

ORIGIN = {"Origin": "http://tauri.localhost"}
BOSTON_KEY = location_key(42.37, -71.11)


@pytest.fixture(autouse=True)
def _quick_catch_up(monkeypatch):
    """The background refresh after a layouts save waits half a second and keeps 5 s between two: not for these tests."""
    monkeypatch.setattr(server, "CATCH_UP_DEBOUNCE_S", 0.05)
    monkeypatch.setattr(server, "CATCH_UP_MIN_GAP_S", 0.0)


def ticker(symbol, price=100.0):
    return {"symbol": symbol, "name": symbol, "price": price, "prev_close": price - 1, "change": 1.0, "change_pct": 1.0, "history": [price - 1, price],
            "history_times": [1_794_493_500, 1_794_493_800], "history_period": "1d", "session_high": price, "session_low": price - 1}


class FinanceFake:
    def __init__(self, fail=()):
        self.seen = []
        self.fail = set(fail)
        self.lock = threading.Lock()

    def __call__(self, value):
        with self.lock:
            self.seen.append(list(value["symbols"]))
        good = [s for s in value["symbols"] if s not in self.fail]
        return {"tickers": {s: ticker(s) for s in good}, "errors": {s: "no data" for s in value["symbols"] if s in self.fail}}


class WeatherFake:
    """Takes {"location": place}; the temperature tells the places apart."""

    def __init__(self, fail=(), delay=0.0):
        self.seen = []
        self.fail = set(fail)
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, value):
        place = value["location"]
        with self.lock:
            self.seen.append(place)
        if self.delay:
            time.sleep(self.delay)
        if place["name"] in self.fail:
            raise SourceUnavailable(f"METAR: HTTP 500; Open-Meteo: down ({place['name'][:1]})")
        return {**WEATHER_OK, "temperature": float(round(place["latitude"])), "location_name": place["name"],
                "source": f"{place['station']}_METAR" if place.get("station") else "OPEN_METEO"}


def markets(item_id, symbols=None):
    item = {"id": item_id, "widget": "markets", "x": 0, "y": 0, "w": 4, "h": 4}
    if symbols is not None:
        item["settings"] = {"symbols": symbols}
    return item


def weather_card(item_id, name=None, latitude=None, longitude=None):
    item = {"id": item_id, "widget": "weather", "x": 4, "y": 0, "w": 3, "h": 4}
    if name is not None:
        item["settings"] = {"location": {"name": name, "latitude": latitude, "longitude": longitude}}
    return item


def document(*layouts, active=None):
    return {"version": 2, "active": active, "layouts": [{"id": lid, "name": lid, "hint": "", "items": items} for lid, items in layouts]}


def put_layouts(client, body, headers=ORIGIN):
    return client.put("/api/layouts", content=json.dumps(body), headers=headers)


def tickers(client):
    """The symbols of the finance payload (none while there is no payload)."""
    response = client.get("/api/finance")
    return set(response.json()["tickers"]) if response.status_code == 200 else set()


def put_settings(client, widget, body):
    return client.put(f"/api/widget-settings/{widget}", content=json.dumps(body), headers=ORIGIN)


def union_of(client, widget):
    return client.app.state.union.get(widget)


def app_with(**kwargs):
    kwargs.setdefault("finance", FinanceFake())
    kwargs.setdefault("weather", WeatherFake())
    return make_app(**kwargs)


# --- the union follows the saved layouts ------------------------------------------------------------------------------------


def test_a_fresh_app_fetches_the_default_symbols_and_the_default_place():
    with TestClient(app_with()) as client:
        assert union_of(client, "markets") == {"symbols": ["VOO", "SCHD"], "capped": []}
        weather = union_of(client, "weather")
    assert [place["name"] for place in weather["locations"]] == ["Boston, MA"] and weather["default"] == BOSTON_KEY


def test_a_layouts_put_makes_the_next_fetch_cover_every_cards_symbols():
    finance = FinanceFake()
    with TestClient(app_with(finance=finance)) as client:
        saved = put_layouts(client, document(("a", [markets("m1", ["AAPL", "MSFT"]), markets("m2", ["GOOG"])])))
        assert saved.status_code == 200
        assert union_of(client, "markets")["symbols"] == ["AAPL", "MSFT", "GOOG", "VOO", "SCHD"]
        client.post("/api/finance/refresh")
        body = client.get("/api/finance").json()
    assert set(body["tickers"]) == {"AAPL", "MSFT", "GOOG", "VOO", "SCHD"} and body["capped"] == []
    assert finance.seen[-1] == ["AAPL", "MSFT", "GOOG", "VOO", "SCHD"]


def test_a_saved_layouts_file_is_the_union_at_startup_with_nothing_fetched_yet(tmp_path):
    path = tmp_path / "dashboard-layouts.json"
    path.write_text(json.dumps(document(("a", [markets("m1", ["AAPL"])]))), encoding="utf-8")
    finance = FinanceFake()
    with TestClient(make_app(layouts_path=path, finance=finance, weather=WeatherFake())) as client:
        assert union_of(client, "markets")["symbols"] == ["AAPL", "VOO", "SCHD"]
    assert finance.seen == [] or finance.seen[0] == ["AAPL", "VOO", "SCHD"]  # (the test client does not start the refresher)


def test_the_union_is_recomputed_on_a_layouts_put_that_removes_a_layout():
    with TestClient(app_with()) as client:
        put_layouts(client, document(("a", [markets("m1", ["AAA"])]), ("b", [markets("m2", ["BBB"])])))
        assert "BBB" in union_of(client, "markets")["symbols"]
        put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        assert "BBB" not in union_of(client, "markets")["symbols"]


def test_a_layout_with_a_cap_beyond_sixteen_symbols_reports_the_rest_and_the_backend_fetches_only_sixteen():
    finance = FinanceFake()
    names = [f"S{n:02d}" for n in range(20)]
    cards = [markets(f"m{n}", names[n * 4 : n * 4 + 4]) for n in range(5)]
    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", cards)))
        client.post("/api/finance/refresh")
        body = client.get("/api/finance").json()
    assert len(finance.seen[-1]) == 16 and finance.seen[-1] == names[:16]
    assert set(body["tickers"]) == set(names[:16]) and body["capped"] == names[16:]


def test_the_capped_list_reaches_the_stream_and_the_cached_payload_without_a_new_fetch():
    finance = FinanceFake()
    names = [f"S{n:02d}" for n in range(17)]
    with TestClient(app_with(finance=finance)) as client:
        client.post("/api/finance/refresh")
        assert client.get("/api/finance").json()["capped"] == []
        before = client.app.state.cache.version("finance")
        put_layouts(client, document(("a", [markets("m1", names[:8]), markets("m2", names[8:16]), markets("m3", names[16:])])))
        # the cached payload changed at once (nothing invalidated: it still answers 200), whatever the refresh does next
        assert client.get("/api/finance").status_code == 200
        assert client.app.state.cache.version("finance") > before
        assert wait_until(lambda: client.get("/api/finance").json()["capped"] == ["S16"])


def test_a_layouts_put_that_changes_nothing_in_the_union_fetches_nothing_new():
    finance, weather = FinanceFake(), WeatherFake()
    with TestClient(app_with(finance=finance, weather=weather)) as client:
        put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        assert wait_until(lambda: len(finance.seen) >= 1)
        client.post("/api/finance/refresh")
        calls, weather_calls = len(finance.seen), len(weather.seen)
        put_layouts(client, document(("a", [markets("m1", ["AAA"])]), ("b", [])))  # a new empty layout: the union is the same
        put_layouts(client, document(("a", [markets("m1", ["AAA"], )]), ("b", []), ("c", [])))
        time.sleep(0.2)
    assert len(finance.seen) == calls and len(weather.seen) == weather_calls


def test_new_symbols_are_fetched_in_the_background_and_cards_keep_their_data_meanwhile():
    finance = FinanceFake()
    with TestClient(app_with(finance=finance)) as client:
        client.post("/api/finance/refresh")
        assert set(client.get("/api/finance").json()["tickers"]) == {"VOO", "SCHD"}
        put_layouts(client, document(("a", [markets("m1", ["AAPL"])])))
        assert client.get("/api/finance").status_code == 200  # never invalidated: no "not available yet"
        assert wait_until(lambda: "AAPL" in tickers(client))
        body = client.get("/api/finance").json()
    assert set(body["tickers"]) == {"AAPL", "VOO", "SCHD"}


def test_a_symbol_dropped_by_a_layouts_put_leaves_the_payload_at_once():
    finance = FinanceFake()
    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", ["AAA", "BBB"])])))
        assert wait_until(lambda: "BBB" in tickers(client))
        put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        body = client.get("/api/finance").json()
    assert "BBB" not in body["tickers"] and "AAA" in body["tickers"]


def test_a_burst_of_layouts_puts_ends_with_the_last_unions_symbols_and_few_fetches(monkeypatch):
    monkeypatch.setattr(server, "CATCH_UP_DEBOUNCE_S", 0.4)
    finance = FinanceFake()
    with TestClient(app_with(finance=finance)) as client:
        for n in range(12):
            put_layouts(client, document(("a", [markets("m1", [f"X{n}"])])))
        assert wait_until(lambda: tickers(client) >= {"X11", "VOO", "SCHD"})
        body = client.get("/api/finance").json()
    assert "X0" not in body["tickers"] and "X10" not in body["tickers"]
    assert len(finance.seen) <= 2  # not one fetch per save


def test_catch_up_fetches_of_one_source_keep_the_minimum_gap(monkeypatch):
    monkeypatch.setattr(server, "CATCH_UP_DEBOUNCE_S", 0.0)
    monkeypatch.setattr(server, "CATCH_UP_MIN_GAP_S", 0.6)
    times = []

    def finance(value):
        times.append(time.monotonic())
        return {"tickers": {s: ticker(s) for s in value["symbols"]}, "errors": {}}

    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        assert wait_until(lambda: "AAA" in tickers(client))
        put_layouts(client, document(("a", [markets("m1", ["BBB"])])))
        assert wait_until(lambda: "BBB" in tickers(client), timeout=5)
    assert len(times) == 2 and times[1] - times[0] >= 0.55


def test_a_fetch_whose_union_changed_meanwhile_is_redone_with_the_new_union():
    gate, entered = threading.Event(), threading.Event()
    seen = []

    def finance(value):
        seen.append(list(value["symbols"]))
        if len(seen) == 1:
            entered.set()
            gate.wait(5)
        return {"tickers": {s: ticker(s) for s in value["symbols"]}, "errors": {}}

    with TestClient(app_with(finance=finance)) as client:
        poster = threading.Thread(target=lambda: client.post("/api/finance/refresh"))
        poster.start()
        assert entered.wait(5)
        put_layouts(client, document(("a", [markets("m1", ["NEW"])])))
        gate.set()
        poster.join(5)
        assert wait_until(lambda: "NEW" in tickers(client))
    assert seen[0] == ["VOO", "SCHD"] and seen[-1][0] == "NEW"


def test_a_layouts_put_before_the_first_fetch_does_not_invalidate_or_crash():
    with TestClient(app_with()) as client:
        response = put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        assert response.status_code == 200
        assert client.app.state.cache.get("finance") is None or client.get("/api/finance").status_code in (200, 503)


# --- the settings PUT ------------------------------------------------------------------------------------------------------


def test_a_markets_settings_put_changes_the_default_in_the_union_and_refreshes():
    finance = FinanceFake()
    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        response = put_settings(client, "markets", {"symbols": ["ZZZ"]})
        assert response.status_code == 200
        assert union_of(client, "markets")["symbols"] == ["AAA", "ZZZ"]
        body = client.get("/api/finance").json()
    assert set(body["tickers"]) == {"AAA", "ZZZ"}  # the PUT waited for the refresh, as before


def test_a_markets_settings_put_still_invalidates_the_cached_payload_before_refreshing():
    release = threading.Event()

    def slow_finance(value):
        if getattr(slow_finance, "ready", False):
            release.wait(5)
        return {"tickers": {s: ticker(s) for s in value["symbols"]}, "errors": {}}

    with TestClient(app_with(finance=slow_finance)) as client:
        client.post("/api/finance/refresh")
        slow_finance.ready = True
        poster = threading.Thread(target=lambda: put_settings(client, "markets", {"symbols": ["NEWD"]}))
        poster.start()
        assert wait_until(lambda: client.get("/api/finance").status_code == 503)  # invalidated, as in stage 1
        release.set()
        poster.join(10)
        assert wait_until(lambda: client.get("/api/finance").status_code == 200)


def test_a_weather_settings_put_makes_the_new_default_place_part_of_the_union():
    weather = WeatherFake()
    paris = {"location": {"name": "Paris", "latitude": 48.85, "longitude": 2.35}}
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Rome", 41.9, 12.5)])))
        response = put_settings(client, "weather", paris)
        assert response.status_code == 200
        names = [place["name"] for place in union_of(client, "weather")["locations"]]
    assert names == ["Rome", "Paris"]


# --- the weather payload: a per-place map, and the stage 1 shape at the top level -------------------------------------------


def test_one_place_gives_a_map_of_one_and_the_old_shape_at_the_top_level():
    with TestClient(app_with()) as client:
        client.post("/api/weather/refresh")
        body = client.get("/api/weather").json()
    assert list(body["locations"]) == [BOSTON_KEY] and body["default"] == BOSTON_KEY
    reading = body["locations"][BOSTON_KEY]
    assert body["temperature"] == reading["temperature"] and body["location_name"] == "Boston, MA"
    assert reading["fetched_at"] == body["fetched_at"] and reading["stale"] is False and reading["error"] is None
    assert body["errors"] == {} and body["capped"] == [] and body["stale"] is False and body["error"] is None


def test_two_cards_with_different_places_each_get_their_own_reading():
    weather = WeatherFake()
    paris = weather_card("w2", "Paris", 48.85, 2.35)
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", [weather_card("w1"), paris])))
        client.post("/api/weather/refresh")
        body = client.get("/api/weather").json()
    assert set(body["locations"]) == {BOSTON_KEY, location_key(48.85, 2.35)}
    assert body["locations"][BOSTON_KEY]["location_name"] == "Boston, MA" and body["locations"][location_key(48.85, 2.35)]["location_name"] == "Paris"
    assert body["locations"][BOSTON_KEY]["temperature"] == 42.0 and body["locations"][location_key(48.85, 2.35)]["temperature"] == 49.0
    assert body["default"] == BOSTON_KEY and body["temperature"] == 42.0  # the old reader sees the default place


def test_each_place_has_its_own_cache_entry_and_a_place_that_leaves_loses_it():
    with TestClient(app_with()) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        cache = client.app.state.cache
        paris, boston = f"weather:{location_key(48.85, 2.35)}", f"weather:{BOSTON_KEY}"
        assert {name for name in cache.keys() if name.startswith("weather:")} == {paris, boston}
        put_layouts(client, document(("a", [weather_card("w1")])))
        assert {name for name in cache.keys() if name.startswith("weather:")} == {boston}
        assert list(client.get("/api/weather").json()["locations"]) == [BOSTON_KEY]


def test_the_per_place_keys_are_cached_but_never_streamed_or_listed_in_health():
    with TestClient(app_with()) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        hub = client.app.state.hub
        hub._mark("weather:123_456")  # (what the cache's change callback does for such a key)
        assert hub.subscribers == 0
        assert set(client.get("/api/health").json()["caches"]) == {"weather", "finance", "hn", "news", "system", "git"}


def test_a_place_that_fails_while_another_succeeds_is_stale_alone_and_the_card_keeps_its_last_reading():
    weather = WeatherFake()
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        weather.fail.add("Paris")
        client.post("/api/weather/refresh")
        body = client.get("/api/weather").json()
    paris, boston = body["locations"][location_key(48.85, 2.35)], body["locations"][BOSTON_KEY]
    assert paris["stale"] is True and "HTTP 500" in paris["error"] and paris["temperature"] == 49.0
    assert boston["stale"] is False and boston["error"] is None
    assert body["stale"] is True and "HTTP 500" in body["error"]


def test_a_place_that_never_succeeded_is_listed_under_errors_not_locations():
    weather = WeatherFake(fail={"Paris"})
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        body = client.get("/api/weather").json()
    assert list(body["locations"]) == [BOSTON_KEY]
    assert list(body["errors"]) == [location_key(48.85, 2.35)] and "HTTP 500" in body["errors"][location_key(48.85, 2.35)]


def test_when_every_place_fails_the_first_error_is_the_sources_error_as_before():
    weather = WeatherFake(fail={"Paris", "Boston, MA"})
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        response = client.post("/api/weather/refresh")
        assert response.status_code == 503
        assert "HTTP 500" in client.app.state.cache.get("weather").error


def test_the_weather_cap_is_four_places_and_the_rest_are_reported_in_capped():
    weather = WeatherFake()
    cards = [weather_card(f"w{n}", f"P{n}", 10.0 + 5 * n, 20.0) for n in range(6)]
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", cards)))
        client.post("/api/weather/refresh")
        body = client.get("/api/weather").json()
    assert len(body["locations"]) == 4 and len({place["name"] for place in weather.seen}) == 4
    assert body["capped"] == [location_key(10.0 + 5 * 4, 20.0), location_key(10.0 + 5 * 5, 20.0)]
    assert not any(place["name"] in ("P4", "P5") for place in weather.seen)


def test_places_are_fetched_side_by_side_not_one_after_the_other():
    weather = WeatherFake(delay=0.3)
    cards = [weather_card(f"w{n}", f"P{n}", 10.0 + 5 * n, 20.0) for n in range(4)]
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", cards)))
        started = time.monotonic()
        client.post("/api/weather/refresh")
        took = time.monotonic() - started
    assert took < 0.9  # four 0.3 s fetches one after the other would take 1.2 s


def test_a_new_place_is_fetched_in_the_background_after_a_layouts_put():
    weather = WeatherFake()
    with TestClient(app_with(weather=weather)) as client:
        client.post("/api/weather/refresh")
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        assert client.get("/api/weather").status_code == 200
        assert wait_until(lambda: location_key(48.85, 2.35) in client.get("/api/weather").json()["locations"])


def test_a_place_dropped_by_a_layouts_put_leaves_the_payload_at_once():
    with TestClient(app_with()) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        put_layouts(client, document(("a", [weather_card("w1", "Rome", 41.9, 12.5)])))
        body = client.get("/api/weather").json()
    assert location_key(48.85, 2.35) not in body["locations"] and BOSTON_KEY in body["locations"]


# --- stations: the server picks them -----------------------------------------------------------------------------------------


def test_a_cards_place_gets_its_station_from_the_finder_once_and_the_clients_station_is_ignored():
    weather = WeatherFake()
    calls = []

    def finder(latitude, longitude):
        calls.append((latitude, longitude))
        return "LFPG"

    card = {"id": "w1", "widget": "weather", "x": 0, "y": 0, "w": 3, "h": 4,
            "settings": {"location": {"name": "Paris", "latitude": 48.85, "longitude": 2.35, "station": "XXXX"}}}
    with TestClient(app_with(weather=weather, station_finder=finder)) as client:
        put_layouts(client, document(("a", [card])))
        client.post("/api/weather/refresh")
        client.post("/api/weather/refresh")
    paris = [place for place in weather.seen if place["name"] == "Paris"]
    assert len(calls) == 1 and all(place["station"] == "LFPG" for place in paris)


def test_the_default_places_station_is_used_without_a_lookup():
    weather = WeatherFake()
    calls = []
    with TestClient(app_with(weather=weather, station_finder=lambda a, b: calls.append(1))) as client:
        client.post("/api/weather/refresh")
    assert calls == [] and weather.seen[0]["station"] == "KBOS"


def test_a_failed_station_lookup_means_open_meteo_only_and_is_retried_after_a_while(monkeypatch):
    weather = WeatherFake()
    answers = iter([None, "LFPG"])
    calls = []

    def finder(latitude, longitude):
        calls.append(1)
        return next(answers)

    monkeypatch.setattr(server, "STATION_TTL_S", 0.05)
    with TestClient(app_with(weather=weather, station_finder=finder)) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        first = [p for p in weather.seen if p["name"] == "Paris"][-1]
        time.sleep(0.1)
        client.post("/api/weather/refresh")
        later = [p for p in weather.seen if p["name"] == "Paris"][-1]
    assert first["station"] is None and later["station"] == "LFPG" and len(calls) == 2


def test_a_station_finder_that_raises_is_a_miss_not_a_failed_fetch():
    def finder(latitude, longitude):
        raise RuntimeError("boom")

    with TestClient(app_with(station_finder=finder)) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        assert location_key(48.85, 2.35) in client.get("/api/weather").json()["locations"]


# --- a zero-argument fake (the old tests') still works -----------------------------------------------------------------------


def test_a_zero_argument_weather_fetcher_serves_every_place():
    with TestClient(make_app(weather=Script(WEATHER_OK))) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        body = client.get("/api/weather").json()
    assert len(body["locations"]) == 2 and body["temperature"] == WEATHER_OK["temperature"]


# --- _fetch_places -----------------------------------------------------------------------------------------------------------


PLACES = [{"name": "A", "latitude": 1.0, "longitude": 1.0}, {"name": "B", "latitude": 2.0, "longitude": 2.0}]


def test_fetch_places_with_one_place_runs_inline_and_lets_its_exception_out():
    thread = []

    def fetch(place):
        thread.append(threading.current_thread())
        raise SourceUnavailable("down")

    with pytest.raises(SourceUnavailable, match="down"):
        server._fetch_places(fetch, PLACES[:1], 5)
    assert thread == [threading.current_thread()]


def test_fetch_places_reports_each_places_outcome():
    def fetch(place):
        if place["name"] == "B":
            raise SourceUnavailable("B is down")
        return {"temperature": 1.0}

    result = server._fetch_places(fetch, PLACES, 5)
    assert result == {"locations": {"100_100": {"payload": {"temperature": 1.0}}, "200_200": {"error": "B is down"}}}


def test_fetch_places_with_every_place_failing_raises_the_first_failure():
    def fetch(place):
        raise SourceUnavailable(f"{place['name']} down")

    with pytest.raises(SourceUnavailable, match="A down"):
        server._fetch_places(fetch, PLACES, 5)


def test_an_unexpected_error_in_one_place_is_named_by_its_type_only(caplog):
    def fetch(place):
        if place["name"] == "B":
            raise KeyError("secret-detail")
        return {"temperature": 1.0}

    with caplog.at_level(logging.ERROR):
        result = server._fetch_places(fetch, PLACES, 5)
    assert result["locations"]["200_200"] == {"error": "unexpected error: KeyError"}
    assert "secret-detail" not in result["locations"]["200_200"]["error"]


def test_a_place_that_hangs_past_the_budget_is_reported_late_and_the_others_still_count():
    gate = threading.Event()

    def fetch(place):
        if place["name"] == "B":
            gate.wait(5)
        return {"temperature": 1.0}

    started = time.monotonic()
    result = server._fetch_places(fetch, PLACES, 0.1)
    gate.set()
    assert time.monotonic() - started < 2
    assert result["locations"]["100_100"] == {"payload": {"temperature": 1.0}}
    assert result["locations"]["200_200"]["error"].startswith("timeout after")


def test_places_fetch_on_daemon_threads_so_a_hung_one_cannot_hold_the_process():
    seen = []
    gate = threading.Event()

    def fetch(place):
        seen.append(threading.current_thread().daemon)
        if place["name"] == "B":
            gate.wait(5)
        return {}

    server._fetch_places(fetch, PLACES, 0.05)
    gate.set()
    assert seen == [True, True]


# --- no private data in the logs ---------------------------------------------------------------------------------------------


def test_the_union_is_logged_as_counts_only(caplog):
    cards = [markets("m1", ["ZQXVSYM", "OTHERSYM"]), weather_card("w1", "Secretville", 12.34, 56.78)]
    with caplog.at_level(logging.DEBUG):
        with TestClient(app_with()) as client:
            put_layouts(client, document(("a", cards)))
            put_settings(client, "markets", {"symbols": ["DEFAULTSYM"]})
            client.post("/api/finance/refresh")
            client.post("/api/weather/refresh")
    text = caplog.text
    assert "fetch union" in text
    for private in ("ZQXVSYM", "OTHERSYM", "DEFAULTSYM", "Secretville", "1234", "5678"):
        assert private not in text


def test_the_capped_symbols_are_not_logged(caplog):
    names = [f"CAPSYM{n:02d}" for n in range(18)]
    with caplog.at_level(logging.DEBUG):
        with TestClient(app_with()) as client:
            put_layouts(client, document(("a", [markets("m1", names[:8]), markets("m2", names[8:16]), markets("m3", names[16:])])))
    assert "CAPSYM" not in caplog.text and "2 capped" in caplog.text


# --- the ticker route knows the union ----------------------------------------------------------------------------------------


def test_the_symbol_route_answers_from_the_cache_for_a_symbol_of_any_card_and_looks_others_up():
    looked = []

    def lookup(symbol):
        looked.append(symbol)
        return ticker(symbol)

    with TestClient(app_with(ticker_fetcher=lookup)) as client:
        put_layouts(client, document(("a", [markets("m1", ["CARDSYM"])])))
        client.post("/api/finance/refresh")
        assert client.get("/api/finance/CARDSYM").status_code == 200
        assert looked == []
        assert client.get("/api/finance/ELSE").status_code == 200
    assert looked == ["ELSE"]


# --- the hung-source guard still holds with several places -------------------------------------------------------------------


def test_a_hung_weather_fetch_is_a_timeout_with_one_place():
    hang = Hang()
    with TestClient(app_with(weather=lambda: hang.run(), fetch_timeout_s=0.05)) as client:
        response = client.post("/api/weather/refresh")
        error = client.app.state.cache.get("weather").error
        hang.gate.set()
    assert response.status_code == 503 and "timeout" in error


# --- more cases found by the mutants -----------------------------------------------------------------------------------------


def test_when_the_default_place_fails_the_top_level_describes_the_first_place_that_has_a_reading():
    weather = WeatherFake(fail={"Boston, MA"})
    with TestClient(app_with(weather=weather)) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Paris", 48.85, 2.35)])))
        client.post("/api/weather/refresh")
        body = client.get("/api/weather").json()
    paris = location_key(48.85, 2.35)
    assert body["default"] == paris and body["temperature"] == 49.0 and body["location_name"] == "Paris"
    assert list(body["errors"]) == [BOSTON_KEY]


def test_a_settings_put_that_moves_the_default_place_drops_the_old_places_entry_when_the_refresh_stores():
    with TestClient(app_with()) as client:
        client.post("/api/weather/refresh")
        cache = client.app.state.cache
        assert {n for n in cache.keys() if n.startswith("weather:")} == {f"weather:{BOSTON_KEY}"}
        put_settings(client, "weather", {"location": {"name": "Paris", "latitude": 48.85, "longitude": 2.35}})
        assert {n for n in cache.keys() if n.startswith("weather:")} == {f"weather:{location_key(48.85, 2.35)}"}
        assert list(client.get("/api/weather").json()["locations"]) == [location_key(48.85, 2.35)]


def test_the_station_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(server, "STATION_CACHE_SIZE", 1)
    calls = []

    def finder(latitude, longitude):
        calls.append(round(latitude))
        return "LFPG"

    cards = [weather_card("w1", "A", 10.0, 20.0), weather_card("w2", "B", 30.0, 40.0)]
    with TestClient(app_with(station_finder=finder)) as client:
        put_layouts(client, document(("a", cards)))
        client.post("/api/weather/refresh")
        client.post("/api/weather/refresh")
    assert sorted(calls) == [10, 10, 30, 30]  # each lookup evicted the other place's, so the second round asked again


def test_a_weather_fetch_whose_union_changed_meanwhile_is_redone_with_the_new_union(monkeypatch):
    monkeypatch.setattr(server, "CATCH_UP_DEBOUNCE_S", 30.0)  # only the redo can bring the new place: no background refresh
    gate, entered = threading.Event(), threading.Event()
    seen = []

    def weather(value):
        seen.append(value["location"]["name"])
        if len(seen) == 1:
            entered.set()
            gate.wait(5)
        return {**WEATHER_OK, "location_name": value["location"]["name"]}

    with TestClient(app_with(weather=weather)) as client:
        poster = threading.Thread(target=lambda: client.post("/api/weather/refresh"))
        poster.start()
        assert entered.wait(5)
        put_layouts(client, document(("a", [weather_card("w1", "Rome", 41.9, 12.5)])))
        gate.set()
        poster.join(5)
        body = client.get("/api/weather").json()
    assert seen[0] == "Boston, MA" and "Rome" in seen[1:]
    assert location_key(41.9, 12.5) in body["locations"]


def test_the_weather_cap_prefers_the_active_layout_then_the_most_recently_saved():
    def four_places(prefix, base):
        return [weather_card(f"{prefix}{n}", f"{prefix}{n}", base + 5.0 * n, 20.0) for n in range(2)]

    a, b, c = four_places("a", 10.0), four_places("b", 40.0), four_places("c", 70.0)
    with TestClient(app_with()) as client:
        put_layouts(client, document(("a", a), ("b", b), ("c", c), active="a"))
        names = [place["name"] for place in union_of(client, "weather")["locations"]]
        assert names[:2] == ["a0", "a1"] and set(names[2:]) == {"c0", "c1"}  # c was saved after b
        b2 = four_places("b", 41.0)  # only b changes: it is now the most recent
        put_layouts(client, document(("a", a), ("b", b2), ("c", c), active="a"))
        names = [place["name"] for place in union_of(client, "weather")["locations"]]
        assert names[:2] == ["a0", "a1"] and set(names[2:]) == {"b0", "b1"}


def test_a_layouts_put_that_only_drops_symbols_fetches_nothing():
    finance = FinanceFake()
    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", ["AAA", "BBB"])])))
        assert wait_until(lambda: "BBB" in tickers(client))
        calls = len(finance.seen)
        put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        time.sleep(0.3)
    assert len(finance.seen) == calls


def test_the_capped_list_survives_a_failed_refresh():
    names = [f"S{n:02d}" for n in range(17)]
    state = {"fail": False}

    def finance(value):
        if state["fail"]:
            raise SourceUnavailable("Yahoo is down")
        return {"tickers": {s: ticker(s) for s in value["symbols"]}, "errors": {}}

    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", names[:8]), markets("m2", names[8:16]), markets("m3", names[16:])])))
        client.post("/api/finance/refresh")
        assert client.get("/api/finance").json()["capped"] == ["S16"]
        state["fail"] = True
        client.post("/api/finance/refresh")
        body = client.get("/api/finance").json()
    assert body["stale"] is True and body["capped"] == ["S16"] and len(body["tickers"]) == 16


def test_the_stream_hub_ignores_a_cache_key_it_does_not_stream():
    with TestClient(app_with()) as client:
        hub = client.app.state.hub
        watcher = server._Subscriber(set())
        hub._subscribers.add(watcher)
        hub._mark("weather:123_456")
        assert watcher.pending == set() and not watcher.wake.is_set()
        hub._mark("weather")
        assert watcher.pending == {"weather"}
        hub._subscribers.discard(watcher)


def test_a_finance_round_in_which_every_symbol_fails_keeps_the_old_tickers_and_the_capped_list():
    names = [f"S{n:02d}" for n in range(17)]
    state = {"down": False}

    def finance(value):
        if state["down"]:
            return {"tickers": {}, "errors": {s: "no data" for s in value["symbols"]}}
        return {"tickers": {s: ticker(s) for s in value["symbols"]}, "errors": {}}

    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", names[:8]), markets("m2", names[8:16]), markets("m3", names[16:])])))
        client.post("/api/finance/refresh")
        state["down"] = True
        client.post("/api/finance/refresh")
        body = client.get("/api/finance").json()
    assert body["stale"] is True and body["capped"] == ["S16"] and len(body["tickers"]) == 16


def test_a_layouts_put_updates_capped_and_drops_unavailable_symbols_in_the_cached_payload_at_once(monkeypatch):
    monkeypatch.setattr(server, "CATCH_UP_DEBOUNCE_S", 30.0)  # no background refresh before the assertions
    names = [f"S{n:02d}" for n in range(17)]
    finance = FinanceFake(fail={"BAD1"})
    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", ["BAD1", "GOOD"])])))
        monkeypatch.setattr(server, "CATCH_UP_DEBOUNCE_S", 0.0)
        client.post("/api/finance/refresh")
        monkeypatch.setattr(server, "CATCH_UP_DEBOUNCE_S", 30.0)
        body = client.get("/api/finance").json()
        assert "BAD1" in body["unavailable"] and body["capped"] == []
        put_layouts(client, document(("a", [markets("m1", ["GOOD"]), markets("m2", names[:8]), markets("m3", names[8:15]), markets("m4", names[15:16])])))
        body = client.get("/api/finance").json()  # the refresh has not run: this is the adjusted cached payload
    assert body["unavailable"] == {} and body["capped"] == ["S15"] and "BAD1" not in body["tickers"]


def test_store_weather_with_no_reading_at_all_records_the_failure():
    cache = server.Cache(lambda: server.utc_now())
    result = {"locations": {"1_2": {"error": "HTTP 500"}}, "capped": [], "default": "1_2"}
    assert server._store_weather(cache, "weather", result, server.utc_now) is False
    entry = cache.get("weather")
    assert entry is not None and entry.data is None and entry.error == "HTTP 500" and entry.stale is True


def test_a_later_layouts_put_starts_a_new_catch_up_once_the_first_has_ended():
    finance = FinanceFake()
    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", ["AAA"])])))
        assert wait_until(lambda: "AAA" in tickers(client))
        time.sleep(0.4)  # the first catch-up looks once more, finds nothing missing and ends
        put_layouts(client, document(("a", [markets("m1", ["BBB"])])))
        assert wait_until(lambda: "BBB" in tickers(client), timeout=5)


# --- found by the reviewer ----------------------------------------------------------------------------------------------------


def test_a_place_whose_fetch_is_still_running_is_not_started_again():
    gate, started = threading.Event(), []
    busy = set()

    def fetch(place):
        started.append(place["name"])
        if place["name"] == "B":
            gate.wait(5)
        return {"temperature": 1.0}

    first = server._fetch_places(fetch, PLACES, 0.1, busy)
    assert "200_200" in busy and first["locations"]["200_200"]["error"].startswith("timeout")
    second = server._fetch_places(fetch, PLACES, 0.1, busy)
    assert started.count("B") == 1  # no second thread behind the hung one
    assert second["locations"]["200_200"] == {"error": server.STILL_RUNNING}
    assert second["locations"]["100_100"] == {"payload": {"temperature": 1.0}}
    gate.set()
    assert wait_until(lambda: not busy)


def test_the_weather_store_keeps_only_the_places_the_union_holds_now():
    with TestClient(app_with()) as client:
        put_layouts(client, document(("a", [weather_card("w1", "Rome", 41.9, 12.5)])))
        store = client.app.state.refresher._sources[server.WEATHER].store
        stale = {"locations": {location_key(41.9, 12.5): {"payload": {**WEATHER_OK, "location_name": "Rome"}},
                               "9999_9999": {"payload": {**WEATHER_OK, "location_name": "Gone"}}},
                 "capped": ["old"], "default": "9999_9999"}
        assert store(client.app.state.cache, "weather", stale, server.utc_now) is True
        body = client.get("/api/weather").json()
        assert store(client.app.state.cache, "weather", {"locations": {"9999_9999": {"payload": WEATHER_OK}}}, server.utc_now) is False
    assert list(body["locations"]) == [location_key(41.9, 12.5)] and body["capped"] == []
    assert not any(name.endswith("9999_9999") for name in client.app.state.cache.keys())


def test_a_catch_up_that_used_all_its_passes_with_something_missing_starts_a_follow_up(monkeypatch):
    monkeypatch.setattr(server, "CATCH_UP_PASSES", 1)
    calls = []

    def finance(value):
        calls.append(list(value["symbols"]))
        wanted = [s for s in value["symbols"] if s != "NEW" or len(calls) > 1]  # the first round leaves NEW out entirely
        return {"tickers": {s: ticker(s) for s in wanted}, "errors": {}}

    with TestClient(app_with(finance=finance)) as client:
        put_layouts(client, document(("a", [markets("m1", ["NEW"])])))
        assert wait_until(lambda: "NEW" in tickers(client), timeout=5)
    assert len(calls) >= 2
