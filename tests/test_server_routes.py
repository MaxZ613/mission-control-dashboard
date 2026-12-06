"""HTTP contract of the weather / finance / health routes (everything goes through TestClient)."""

import asyncio
import inspect
import socket
import sys
from datetime import datetime, timezone

import children
import pytest
import yfinance
from conftest import NETWORK_GUARD_MESSAGE
from fastapi.testclient import TestClient
from helpers import (
    HN_OK, NEWS_OK, ROOT, SYSTEM_OK, T0_ISO, WEATHER_KEYS, WEATHER_OK, FakeClock, Script, finance_result, make_app, strict_json,
    wait_until,
)

import server
from core.errors import SourceUnavailable
from core.system import SystemUnavailable
from core.weather import WeatherUnavailable

ALL_DOWN = {"VOO": "last_price invalid", "SCHD": "fast_info failed: KeyError"}


# --- before any data, weather ------------------------------------------------------------------------------

def test_every_data_route_is_503_before_the_first_refresh_and_health_says_so():
    with TestClient(make_app()) as client:
        for path, message in [("/api/weather", "weather not available yet"), ("/api/finance", "finance not available yet"),
                              ("/api/finance/VOO", "finance not available yet")]:
            response = client.get(path)
            assert response.status_code == 503 and response.json() == {"detail": {"message": message, "error": None}}
        caches = client.get("/api/health").json()["caches"]
    for key in ("weather", "finance", "hn", "news", "system", "git"):  # wi-c: git
        assert caches[key] == {"has_data": False, "fetched_at": None, "stale": True, "error": "not fetched yet"}


def test_weather_refresh_returns_the_payload_with_cache_fields():
    payload = {**WEATHER_OK, "weathercode": None, "source": "KBOS_METAR"}
    with TestClient(make_app(weather=Script(payload))) as client:
        posted = client.post("/api/weather/refresh")
        fetched = client.get("/api/weather")
    body = strict_json(posted)
    assert posted.status_code == 200 and set(body) == WEATHER_KEYS
    assert {k: body[k] for k in payload} == payload  # weathercode null passes through
    assert (body["fetched_at"], body["stale"], body["error"]) == (T0_ISO, False, None)
    assert fetched.json() == body


def test_weather_success_then_failure_then_success():
    clock = FakeClock()
    reason = "METAR: HTTP 500; Open-Meteo: request failed: ConnectionError"
    weather = Script(WEATHER_OK, WeatherUnavailable(reason), {**WEATHER_OK, "temperature": 50.0})
    with TestClient(make_app(weather=weather, clock=clock)) as client:
        first = client.post("/api/weather/refresh").json()
        clock.advance(minutes=1)
        failed = client.post("/api/weather/refresh")
        clock.advance(minutes=1)
        recovered = client.post("/api/weather/refresh").json()
    assert failed.status_code == 200  # a failed refresh is still 200 with the old data
    failed = failed.json()
    assert (failed["temperature"], failed["stale"], failed["error"]) == (47.9, True, reason)
    assert failed["fetched_at"] == first["fetched_at"] == T0_ISO  # the old fetched_at is kept
    assert (recovered["temperature"], recovered["stale"], recovered["error"]) == (50.0, False, None)
    assert recovered["fetched_at"] == "2026-11-12T22:42:00Z"


def test_weather_failure_before_any_success_is_503_with_the_reason():
    reason = "METAR: HTTP 500; Open-Meteo: HTTP 500"
    with TestClient(make_app(weather=Script(WeatherUnavailable(reason)))) as client:
        response = client.post("/api/weather/refresh")
        health = client.get("/api/health").json()["caches"]["weather"]
    assert response.status_code == 503
    assert response.json()["detail"] == {"message": "weather not available yet", "error": reason}
    assert health == {"has_data": False, "fetched_at": None, "stale": True, "error": reason}


# --- finance: merging, staleness, unavailable --------------------------------------------------------------------

def test_finance_partial_failure_and_recovery():
    clock = FakeClock()
    finance = Script(
        finance_result({"VOO": 600.0, "SCHD": 30.0}),
        finance_result({"SCHD": 31.0}, {"VOO": "fast_info failed: KeyError"}),
        finance_result({"VOO": 602.0, "SCHD": 32.0}),
    )
    with TestClient(make_app(finance=finance, clock=clock)) as client:
        first = client.post("/api/finance/refresh").json()
        clock.advance(minutes=1)
        second = client.post("/api/finance/refresh").json()
        health = client.get("/api/health").json()["caches"]["finance"]
        clock.advance(minutes=1)
        third = client.post("/api/finance/refresh").json()
    assert (first["stale"], first["error"], first["fetched_at"]) == (False, None, T0_ISO)
    assert all(not t["stale"] and t["fetched_at"] == T0_ISO for t in first["tickers"].values())
    voo, schd = second["tickers"]["VOO"], second["tickers"]["SCHD"]
    assert (voo["price"], voo["stale"], voo["error"], voo["fetched_at"]) == (600.0, True, "fast_info failed: KeyError", T0_ISO)
    assert (schd["price"], schd["stale"], schd["error"], schd["fetched_at"]) == (31.0, False, None, "2026-11-12T22:41:00Z")
    assert second["stale"] is True and second["error"] == "VOO: fast_info failed: KeyError"
    assert (health["has_data"], health["stale"], health["error"]) == (True, True, "VOO: fast_info failed: KeyError")
    assert (third["stale"], third["error"]) == (False, None)
    for symbol, price in (("VOO", 602.0), ("SCHD", 32.0)):
        ticker = third["tickers"][symbol]
        assert (ticker["price"], ticker["stale"], ticker["error"], ticker["fetched_at"]) == (price, False, None, "2026-11-12T22:42:00Z")


def test_a_round_with_no_success_keeps_the_old_data_and_fetched_at_a_round_with_one_moves_it():
    clock = FakeClock()
    finance = Script(
        finance_result({"VOO": 600.0, "SCHD": 30.0}),
        finance_result(errors={"VOO": "boom", "SCHD": "bang"}),
        finance_result({"SCHD": 31.0}, {"VOO": "boom"}),
    )
    with TestClient(make_app(finance=finance, clock=clock)) as client:
        client.post("/api/finance/refresh")
        clock.advance(hours=3)
        all_failed = client.post("/api/finance/refresh").json()
        health = client.get("/api/health").json()["caches"]["finance"]
        clock.advance(hours=1)
        one_success = client.post("/api/finance/refresh").json()
    assert all_failed["fetched_at"] == T0_ISO and all_failed["stale"] is True  # no success: time does not move
    assert all(t["fetched_at"] == T0_ISO and t["stale"] for t in all_failed["tickers"].values())
    assert all_failed["error"] == "VOO: boom; SCHD: bang" and health["fetched_at"] == T0_ISO
    assert one_success["fetched_at"] == "2026-11-13T02:40:00Z" and one_success["tickers"]["VOO"]["fetched_at"] == T0_ISO


@pytest.mark.parametrize(
    "result, error",
    [
        pytest.param(finance_result(errors=ALL_DOWN), "VOO: last_price invalid; SCHD: fast_info failed: KeyError", id="all-errors"),
        pytest.param(finance_result(), "no symbols fetched", id="empty-result"),
        pytest.param(RuntimeError("x"), "unexpected error: RuntimeError", id="exception"),
    ],
)
def test_finance_with_no_data_on_the_first_round_is_503_and_health_shows_why(result, error):
    with TestClient(make_app(finance=Script(result))) as client:
        response = client.post("/api/finance/refresh")
        statuses = [client.get("/api/finance").status_code, client.get("/api/finance/VOO").status_code]
        health = client.get("/api/health").json()["caches"]["finance"]
    assert response.status_code == 503 and statuses == [503, 503]
    assert response.json()["detail"] == {"message": "finance not available yet", "error": error}
    assert health == {"has_data": False, "fetched_at": None, "stale": True, "error": error}


def test_a_symbol_that_never_succeeded_is_unavailable_with_its_reason_until_it_succeeds():
    finance = Script(
        finance_result({"VOO": 600.0}, {"SCHD": "last_price invalid"}),
        finance_result({"VOO": 601.0}, {"SCHD": "fast_info failed: KeyError"}),
        finance_result({"VOO": 602.0, "SCHD": 30.0}),
    )
    with TestClient(make_app(finance=finance)) as client:
        first = client.post("/api/finance/refresh").json()
        schd_first = client.get("/api/finance/SCHD")
        second = client.post("/api/finance/refresh").json()
        reason_now = client.get("/api/finance/SCHD").json()["detail"]
        third = client.post("/api/finance/refresh").json()
        schd = client.get("/api/finance/SCHD")
    assert list(first["tickers"]) == ["VOO"] and first["unavailable"] == {"SCHD": "last_price invalid"}
    assert (first["stale"], first["error"]) == (True, "SCHD: last_price invalid")
    assert schd_first.status_code == 503
    assert schd_first.json()["detail"] == {"message": "SCHD not available yet", "error": "last_price invalid"}
    assert second["unavailable"] == {"SCHD": "fast_info failed: KeyError"}  # the reason follows the latest error
    assert reason_now["error"] == "fast_info failed: KeyError"
    assert (third["unavailable"], third["stale"], third["error"]) == ({}, False, None)
    assert schd.status_code == 200 and schd.json()["price"] == 30.0


@pytest.mark.parametrize(
    "second_round, reason",
    [(RuntimeError("boom"), "unexpected error: RuntimeError"), (None, "unexpected error: TypeError")],
    ids=["unexpected", "store-error"],
)
def test_every_finance_failure_path_flags_the_existing_tickers_stale(second_round, reason):
    finance = Script(finance_result({"VOO": 600.0, "SCHD": 30.0}), second_round)
    with TestClient(make_app(finance=finance)) as client:
        client.post("/api/finance/refresh")
        top = client.post("/api/finance/refresh").json()
        voo = client.get("/api/finance/VOO").json()
    assert (top["stale"], top["error"]) == (True, reason)
    assert (voo["stale"], voo["error"], voo["price"], voo["fetched_at"]) == (True, reason, 600.0, T0_ISO)
    assert top["tickers"]["SCHD"]["stale"] is True and top["tickers"]["SCHD"]["error"] == reason


# --- symbol route, methods ---------------------------------------------------------------------------------------

def test_symbol_route_is_case_insensitive_and_unknown_symbols_are_404():
    with TestClient(make_app()) as client:
        before = client.get("/api/finance/XYZ")
        client.post("/api/finance/refresh")
        upper, lower, mixed = (client.get(f"/api/finance/{s}") for s in ("VOO", "voo", "sChD"))
        after = client.get("/api/finance/xyz")
        refresh_path = client.get("/api/finance/refresh")
    assert upper.status_code == lower.status_code == mixed.status_code == 200
    assert lower.json() == upper.json() and lower.json()["symbol"] == "VOO" and mixed.json()["symbol"] == "SCHD"
    assert set(upper.json()) >= {"symbol", "price", "stale", "fetched_at", "error"}
    expected = {"detail": {"message": "unknown symbol: XYZ", "error": None}}
    assert before.status_code == after.status_code == 404 and before.json() == after.json() == expected
    assert refresh_path.status_code == 404  # "refresh" is not a symbol


def test_a_tracked_symbol_missing_from_the_data_without_a_reason_has_a_null_error():
    app = make_app()
    app.state.cache.set_success("finance", {"tickers": {"VOO": {"symbol": "VOO"}}, "unavailable": {}})
    with TestClient(app) as client:
        response = client.get("/api/finance/SCHD")
    assert response.status_code == 503
    assert response.json()["detail"] == {"message": "SCHD not available yet", "error": None}


@pytest.mark.parametrize(
    "method, path",
    [("post", "/api/weather"), ("get", "/api/weather/refresh"), ("post", "/api/finance"), ("post", "/api/health"),
     ("patch", "/api/deadlines"), ("post", "/api/deadlines/archive")],  # wi-b: POST adds and DELETE removes a task now
)
def test_wrong_methods_are_405(method, path):
    with TestClient(make_app()) as client:
        assert getattr(client, method)(path).status_code == 405


# --- GET routes only read the cache ----------------------------------------------------------------------------------

def test_get_routes_never_call_fetchers_never_change_the_cache_and_return_copies():
    calls = []

    def must_not_be_called():
        calls.append(1)
        raise AssertionError("fetcher called by a GET route")

    app = make_app(weather=must_not_be_called, finance=must_not_be_called)
    paths = ["/api/health", "/api/weather", "/api/finance", "/api/finance/VOO", "/api/finance/nope"]
    with TestClient(app) as client:
        for path in paths:  # empty cache
            client.get(path)
        app.state.cache.set_success("weather", WEATHER_OK)
        app.state.cache.set_partial("finance", {"tickers": {"VOO": {"symbol": "VOO", "price": 600.0}}, "unavailable": {}}, "x")
        before = (app.state.cache.get("weather"), app.state.cache.get("finance"))
        for path in paths * 3:  # seeded cache
            client.get(path)
        assert (app.state.cache.get("weather"), app.state.cache.get("finance")) == before
        app.state.cache.get("finance").data["tickers"]["VOO"]["price"] = -1  # mutating a copy changes nothing
        assert client.get("/api/finance/VOO").json()["price"] == 600.0
    assert calls == []


# --- health -------------------------------------------------------------------------------------------------------------

def test_health_shape_uptime_and_state_after_success_and_failure():
    weather = Script(WEATHER_OK, WeatherUnavailable("down"))
    with TestClient(make_app(weather=weather)) as client:
        first = client.get("/api/health").json()
        assert wait_until(lambda: client.get("/api/health").json()["uptime_s"] > first["uptime_s"], timeout=1.0)
        client.post("/api/weather/refresh")
        ok = client.get("/api/health").json()["caches"]["weather"]
        client.post("/api/weather/refresh")
        failed = client.get("/api/health").json()["caches"]["weather"]
    assert set(first) == {"status", "uptime_s", "caches", "deadlines", "stream"} and first["status"] == "ok" and first["uptime_s"] >= 0
    assert set(first["caches"]) == {"weather", "finance", "hn", "news", "system", "git"}  # wi-c: git
    assert ok == {"has_data": True, "fetched_at": T0_ISO, "stale": False, "error": None}
    assert failed == {"has_data": True, "fetched_at": T0_ISO, "stale": True, "error": "down"}


# --- strict JSON, app factory, isolation ----------------------------------------------------------------------------

def test_every_response_is_strict_json():
    with TestClient(make_app()) as client:
        responses = [client.get("/api/health"), client.get("/api/weather"), client.post("/api/weather/refresh"),
                     client.post("/api/finance/refresh"), client.get("/api/finance"), client.get("/api/finance/VOO"),
                     client.get("/api/finance/XYZ"), client.get("/api/deadlines"), client.get("/api/deadlines/archive")]
    for response in responses:
        strict_json(response)
        assert response.headers["content-type"].startswith("application/json")


def test_a_non_finite_number_in_the_cache_is_a_500_never_NaN_in_a_200():
    app = make_app()
    app.state.cache.set_success("weather", {**WEATHER_OK, "temperature": float("nan")})
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/weather")
    assert response.status_code == 500 and "NaN" not in response.text


def test_apps_are_independent_the_module_app_starts_nothing_and_the_default_clock_is_utc():
    first, second = make_app(), make_app()
    assert first.state.cache is not second.state.cache and first.state.refresher is not second.state.refresher
    with TestClient(first) as client:
        client.post("/api/weather/refresh")
    with TestClient(second) as client:
        assert client.get("/api/weather").status_code == 503
    assert server.app.title == "Mission Control Dashboard API" and server.app.state.refresher_task is None
    real = server.create_app(weather_fetcher=Script(WEATHER_OK), finance_fetcher=Script(finance_result({"VOO": 1.0})),
                             start_refresher=False, deadlines_path=ROOT / "no-such" / "d.txt",
                             archive_path=ROOT / "no-such" / "a.txt")
    with TestClient(real, base_url="http://127.0.0.1") as client:
        stamp = client.post("/api/weather/refresh").json()["fetched_at"]
    assert stamp.endswith("Z")
    assert abs((datetime.now(timezone.utc) - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds()) < 60


def test_importing_server_does_not_load_gui_code():
    code = ("import server, sys; assert 'customtkinter' not in sys.modules; "
            "assert not any(m == 'modules' or m.startswith('modules.') for m in sys.modules)")
    result = children.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# --- network guard and T-SAFE support (unchanged in intent) ------------------------------------------------------------

def test_the_network_guard_blocks_external_hosts_but_allows_loopback():
    import requests

    with pytest.raises(RuntimeError, match=NETWORK_GUARD_MESSAGE):
        requests.get("http://example.invalid", timeout=1)
    sock = socket.socket()
    try:
        with pytest.raises(RuntimeError, match=NETWORK_GUARD_MESSAGE):
            sock.connect(("93.184.216.34", 80))
        with pytest.raises(RuntimeError, match=NETWORK_GUARD_MESSAGE):
            sock.connect_ex(("93.184.216.34", 80))
    finally:
        sock.close()
    for lookup in (socket.gethostbyname, socket.gethostbyname_ex):
        with pytest.raises(RuntimeError, match=NETWORK_GUARD_MESSAGE):
            lookup("example.invalid")
    with pytest.raises(RuntimeError, match=NETWORK_GUARD_MESSAGE):
        yfinance.Ticker("VOO")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.socket()
    try:
        client.connect(listener.getsockname())  # loopback is allowed (asyncio's self-pipe needs it)
    finally:
        client.close()
        listener.close()
    assert socket.gethostbyname("localhost").startswith("127.")


def test_create_app_defaults_point_at_the_real_project_files():
    # tests must therefore always override both paths
    params = inspect.signature(server.create_app).parameters
    assert server.ROOT == ROOT
    assert params["deadlines_path"].default == ROOT / "deadlines.txt"
    assert params["archive_path"].default == ROOT / "deadlines_archive.txt"


# --- step 7: Hacker News and news routes (the weather semantics) -----------------------------------------------------

SOURCE_CASES = {"hn": ("hacker news", HN_OK), "news": ("news", NEWS_OK)}


@pytest.mark.parametrize("key", ["hn", "news"])
def test_hn_and_news_follow_the_weather_semantics_503_then_the_cache_then_stale_on_failure(key):
    label, payload = SOURCE_CASES[key]
    script = Script(SourceUnavailable("feed down"), payload, SourceUnavailable("feed down again"))
    app = make_app(**{key: script})
    with TestClient(app) as client:
        assert client.get(f"/api/{key}").json() == {"detail": {"message": f"{label} not available yet", "error": None}}
        failed_first = client.post(f"/api/{key}/refresh")  # no data at all: still a 503, now with the reason
        assert (failed_first.status_code, failed_first.json()["detail"]["error"]) == (503, "feed down")
        posted = client.post(f"/api/{key}/refresh")
        got = client.get(f"/api/{key}")
        stale = client.post(f"/api/{key}/refresh")  # a failed refresh is still a 200, with stale and the error
        calls = script.calls
        client.get(f"/api/{key}")
        assert script.calls == calls  # a GET never fetches
    expected = {**payload, "fetched_at": T0_ISO, "stale": False, "error": None}
    assert posted.status_code == got.status_code == 200 and posted.json() == got.json() == expected
    assert stale.status_code == 200 and stale.json() == {**expected, "stale": True, "error": "feed down again"}
    for response in (failed_first, posted, got, stale):
        strict_json(response)


def test_a_partly_failed_hn_fetch_is_a_200_that_is_stale_and_names_what_failed_without_an_errors_field():
    partial = {**HN_OK, "errors": "2 of 5 stories failed"}
    with TestClient(make_app(hn=Script(partial, HN_OK))) as client:
        body = client.post("/api/hn/refresh").json()
        assert (body["stale"], body["error"], body["stories"]) == (True, "2 of 5 stories failed", HN_OK["stories"])
        assert "errors" not in body and client.get("/api/hn").json() == body
        assert client.get("/api/health").json()["caches"]["hn"]["stale"] is True
        clean = client.post("/api/hn/refresh").json()
    assert (clean["stale"], clean["error"]) == (False, None)


def test_create_app_has_the_documented_intervals_and_the_real_fetchers_as_defaults():
    from core.hn import get_hn
    from core.news import get_news

    parameters = inspect.signature(server.create_app).parameters
    assert (parameters["hn_fetcher"].default, parameters["news_fetcher"].default) == (get_hn, get_news)
    assert (parameters["refresh_interval_s"].default, parameters["hn_interval_s"].default,
            parameters["news_interval_s"].default) == (60.0, 60.0, 900.0)


# --- step 8: system stats --------------------------------------------------------------------------------------------------

def test_system_is_503_before_the_first_sample_then_the_documented_body_and_there_is_no_refresh_route():
    app = make_app(system=Script(SYSTEM_OK), start_refresher=False)
    with TestClient(app) as client:
        assert client.get("/api/system").json() == {"detail": {"message": "system stats not available yet", "error": None}}
        assert client.post("/api/system/refresh").status_code == 404  # the source re-samples every second
        asyncio.run(app.state.refresher.refresh("system"))
        body = client.get("/api/system").json()
    assert body == {**SYSTEM_OK, "fetched_at": T0_ISO, "stale": False, "error": None}
    assert all(isinstance(body[k], float) for k in ("cpu_pct", "ram_pct", "disk_pct")) and isinstance(body["disk_path"], str)
    assert set(body["net"]) == {"recv_bps", "sent_bps"} and set(body["disk_io"]) == {"read_bps", "write_bps"}


def test_a_failed_sample_keeps_the_last_data_and_marks_it_stale_with_the_reason():
    app = make_app(system=Script(SYSTEM_OK, SystemUnavailable("cpu_percent: OSError")), start_refresher=False)
    with TestClient(app) as client:
        asyncio.run(app.state.refresher.refresh("system"))
        asyncio.run(app.state.refresher.refresh("system"))
        body = client.get("/api/system").json()
        health = client.get("/api/health").json()["caches"]["system"]
    assert (body["stale"], body["error"], body["cpu_pct"]) == (True, "cpu_percent: OSError", 12.5)
    assert health == {"has_data": True, "fetched_at": T0_ISO, "stale": True, "error": "cpu_percent: OSError"}
