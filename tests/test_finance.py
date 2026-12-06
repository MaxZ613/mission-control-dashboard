import json
import logging
import math
import sys
from pathlib import Path
from unittest import mock

import pandas as pd
import children
import pytest
import requests
import yfinance
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core import finance as fin

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

property_settings = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

PAYLOAD_KEYS = {
    "symbol", "name", "price", "prev_close", "change", "change_pct",
    "history", "history_times", "history_period", "session_high", "session_low",
}


MISSING = AttributeError("regular_market_previous_close")  # the field is absent (the older fakes' default)


class FakeInfo:
    """Stands in for yfinance fast_info; a field may be an Exception to raise on read. Records which fields were read."""

    def __init__(self, last_price, previous_close, regular_previous_close=MISSING):
        self._values = {"last_price": last_price, "previous_close": previous_close,
                        "regular_market_previous_close": regular_previous_close}
        self.read: list[str] = []

    def _get(self, name):
        self.read.append(name)
        value = self._values[name]
        if isinstance(value, BaseException):
            raise value
        return value

    @property
    def last_price(self):
        return self._get("last_price")

    @property
    def previous_close(self):
        return self._get("previous_close")

    @property
    def regular_market_previous_close(self):
        return self._get("regular_market_previous_close")


class FakeTicker:
    def __init__(self, last_price=100.0, previous_close=99.0, histories=None, fast_info=None,
                 regular_previous_close=MISSING):
        self._fast_info = fast_info if fast_info is not None else FakeInfo(last_price, previous_close,
                                                                           regular_previous_close)
        self.histories = histories if histories is not None else {}
        self.calls: list[tuple[str, str]] = []

    @property
    def fast_info(self):
        if isinstance(self._fast_info, BaseException):
            raise self._fast_info
        return self._fast_info

    def history(self, period, interval):
        self.calls.append((period, interval))
        outcome = self.histories.get(period)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


STAMPS = pd.date_range("2026-11-12 14:30", periods=200, freq="5min", tz="UTC")


def times(*positions):
    """Epoch seconds of the fake rows at these positions."""
    return [int(STAMPS[i].timestamp()) for i in positions]


def first_times(n):
    return times(*range(n))


def frame(closes):
    return pd.DataFrame({"Close": closes}, index=STAMPS[: len(closes)])


def objects(values):
    """A Close column that keeps None / bool / NaN exactly as given."""
    return pd.DataFrame({"Close": pd.Series(values, index=STAMPS[: len(values)], dtype=object)})


def good_history(n=5, start=100.0):
    return frame([start + i for i in range(n)])


@pytest.fixture
def install(monkeypatch):
    """Patch core.finance.yf.Ticker. Values are a FakeTicker or an Exception to raise on construction."""
    created: list[str] = []

    def _install(tickers):
        def factory(symbol):
            created.append(symbol)
            outcome = tickers[symbol]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        monkeypatch.setattr(fin.yf, "Ticker", factory)
        return created

    return _install


def one(install, **kwargs):
    ticker = FakeTicker(**kwargs)
    install({"VOO": ticker})
    return ticker


def both_ok(install):
    install({
        "VOO": FakeTicker(last_price=612.0, previous_close=610.0, histories={"1d": good_history()}),
        "SCHD": FakeTicker(last_price=30.0, previous_close=31.5, histories={"1d": good_history(3, 30.0)}),
    })


# --- network guard (unchanged in intent) -------------------------------------------------------------------

def test_the_guard_blocks_yfinance_and_a_fake_override_wins(install):
    with pytest.raises(RuntimeError, match="network access in tests"):
        yfinance.Ticker("VOO")
    with pytest.raises(RuntimeError, match="network access in tests"):
        yfinance.download("VOO")
    # no fake installed: fetch_ticker reaches the real yf.Ticker, which the guard replaced
    with pytest.raises(fin.TickerUnavailable, match="fast_info failed: RuntimeError"):
        fin.fetch_ticker("VOO")
    ticker = one(install, histories={"1d": good_history()})
    assert fin.fetch_ticker("VOO")["price"] == 100.0 and ticker.calls == [("1d", "5m")]


# --- the payload and its derivations -----------------------------------------------------------------------------

def test_full_payload(install):
    closes = [610.5, 611.25, 613.0, 609.8, 612.34]
    ticker = one(install, last_price=612.34, previous_close=610.01, histories={"1d": frame(closes)})
    payload = fin.fetch_ticker("VOO")
    assert set(payload) == PAYLOAD_KEYS
    assert payload == {
        "symbol": "VOO", "name": "VANGUARD S&P 500 ETF", "price": 612.34, "prev_close": 610.01, "change": 2.33,
        "change_pct": 0.382, "history": closes, "history_times": first_times(5), "history_period": "1d", "session_high": 613.0, "session_low": 609.8,
    }
    assert ticker.calls == [("1d", "5m")]


@pytest.mark.parametrize("symbol, name", [("VOO", "VANGUARD S&P 500 ETF"), ("SCHD", "SCHWAB US DIVIDEND ETF")])
def test_each_tracked_symbol_gets_its_v1_name(install, symbol, name):
    install({symbol: FakeTicker(histories={"1d": good_history()})})
    payload = fin.fetch_ticker(symbol)
    assert (payload["symbol"], payload["name"]) == (symbol, name) and fin.TRACKED[symbol] == name


@pytest.mark.parametrize(
    "price, prev, change, pct",
    [
        (7.123456, 7.0, 0.1235, 1.7637),  # change and percent are rounded to 4 places, the prices are not
        (0.01006, 0.01, 0.0001, 0.6),  # the percent comes from the unrounded change
        (612.34, 610.01, 2.33, 0.382),
        (102, 100, 2.0, 2.0),
        (98, 100, -2.0, -2.0),
        (90.5, 100, -9.5, -9.5),
        (50, 50, 0.0, 0.0),
        (150, 100, 50.0, 50.0),  # the denominator is the previous close
        (100, 150, -50.0, -33.3333),
    ],
)
def test_change_and_percent_math(install, price, prev, change, pct):
    closes = [7.123456789, 7.987654321]
    one(install, last_price=price, previous_close=prev, histories={"1d": frame(closes)})
    payload = fin.fetch_ticker("VOO")
    assert (payload["change"], payload["change_pct"]) == (change, pct)
    assert (payload["price"], payload["prev_close"]) == (float(price), float(prev))  # not rounded
    assert payload["history"] == closes and (payload["session_high"], payload["session_low"]) == (max(closes), min(closes))


# --- the previous close: the regular session's, with previous_close only as a fallback -----------------------------

def test_the_change_is_against_the_regular_sessions_previous_close(install):
    """VOO on 2026-11-25 after the close: Yahoo's fast_info.previous_close read 658.83 (about the day's own close), so the
    card showed +0.04 (0.0%); the day really moved -1.84 (-0.28%) from the 24 Nov close of 660.71."""
    one(install, last_price=658.87, previous_close=658.83, regular_previous_close=660.71, histories={"1d": good_history()})
    payload = fin.fetch_ticker("VOO")
    assert (payload["prev_close"], payload["change"], payload["change_pct"]) == (660.71, -1.84, -0.2785)


def test_previous_close_is_not_read_when_the_regular_close_is_good(install):
    ticker = one(install, last_price=100.0, previous_close=KeyError("previous_close"), regular_previous_close=98.0,
                 histories={"1d": good_history()})
    payload = fin.fetch_ticker("VOO")  # a broken fallback field can't fail a good quote
    assert payload["prev_close"] == 98.0 and "previous_close" not in ticker.fast_info.read


@pytest.mark.parametrize("regular", [MISSING, KeyError("regularMarketPreviousClose"), RuntimeError("x"), None, 0, -5.0,
                                     float("nan"), float("inf"), True, "abc"])
def test_a_missing_or_bad_regular_close_falls_back_to_previous_close(install, regular):
    one(install, last_price=102.0, previous_close=100.0, regular_previous_close=regular, histories={"1d": good_history()})
    payload = fin.fetch_ticker("VOO")
    assert (payload["prev_close"], payload["change"], payload["change_pct"]) == (100.0, 2.0, 2.0)


def test_a_numeric_string_regular_close_is_accepted_like_the_other_fields(install):
    one(install, last_price=102.0, previous_close=1.0, regular_previous_close="100", histories={"1d": good_history()})
    assert fin.fetch_ticker("VOO")["prev_close"] == 100.0


@pytest.mark.parametrize("fallback", [None, 0, float("nan")])
def test_both_closes_bad_is_previous_close_invalid(install, fallback):
    one(install, last_price=102.0, previous_close=fallback, regular_previous_close=None, histories={"1d": good_history()})
    with pytest.raises(fin.TickerUnavailable, match="previous_close invalid"):
        fin.fetch_ticker("VOO")


def test_a_failing_fallback_read_is_fast_info_failed(install):
    one(install, last_price=102.0, previous_close=KeyError("previous_close"), regular_previous_close=None,
        histories={"1d": good_history()})
    with pytest.raises(fin.TickerUnavailable, match="fast_info failed: KeyError"):
        fin.fetch_ticker("VOO")


def test_the_real_fast_info_has_the_regular_close_field():
    """The fix relies on yfinance's own field name: a rename in an upgrade would silently send every quote back to the
    wrong close, so pin it on the installed class (no network)."""
    from yfinance.scrapers.quote import FastInfo
    assert isinstance(getattr(FastInfo, "regular_market_previous_close", None), property)
    assert isinstance(getattr(FastInfo, "previous_close", None), property)


# --- history: the fallback, filtering and the failure cases (one table) -----------------------------------------------

BAD_CLOSES = [3.0, float("nan"), float("inf"), float("-inf"), -1.0, 0.0, True, False, None, 4.0]
HISTORY_CASES = [
    pytest.param(frame([5.0]), frame([1.0, 2.0, 3.0]), [1.0, 2.0, 3.0], "2d", id="one-point-falls-back"),
    pytest.param(frame([1.0, 2.0]), good_history(9), [1.0, 2.0], "1d", id="exactly-two-points-no-fallback"),
    pytest.param(frame([]), good_history(4, 10.0), [10.0, 11.0, 12.0, 13.0], "2d", id="empty-frame"),
    pytest.param(None, good_history(4, 10.0), [10.0, 11.0, 12.0, 13.0], "2d", id="none"),
    pytest.param(pd.DataFrame({"Open": [1.0, 2.0]}), good_history(4, 10.0), [10.0, 11.0, 12.0, 13.0], "2d", id="no-close-column"),
    pytest.param(pd.DataFrame(), good_history(4, 10.0), [10.0, 11.0, 12.0, 13.0], "2d", id="no-columns"),
    pytest.param(requests.ConnectionError("down"), good_history(4, 10.0), [10.0, 11.0, 12.0, 13.0], "2d", id="raises-connection"),
    pytest.param(RuntimeError("boom"), good_history(4, 10.0), [10.0, 11.0, 12.0, 13.0], "2d", id="raises-generic"),
    pytest.param(frame([float("nan")] * 2), good_history(4, 10.0), [10.0, 11.0, 12.0, 13.0], "2d", id="all-nan"),
    pytest.param(objects(BAD_CLOSES), good_history(9), [3.0, 4.0], "1d", id="bad-closes-are-filtered"),
    pytest.param(objects([3.0, float("nan"), 0.0, -2.0, True]), good_history(3, 20.0), [20.0, 21.0, 22.0], "2d", id="filtering-triggers-fallback"),
    pytest.param(frame([5.0]), frame([6.0]), [6.0], "2d", id="fallback-result-used-even-if-short"),
    pytest.param(pd.DataFrame({"Close": ["1.5", "2.5"]}, index=STAMPS[:2]), good_history(9), [1.5, 2.5], "1d", id="numeric-string-closes"),
    pytest.param(frame([]), frame([]), [], "2d", id="both-empty"),
    pytest.param(None, None, [], "2d", id="both-none"),
    pytest.param(RuntimeError("a"), RuntimeError("b"), [], "2d", id="both-raise"),
    pytest.param(pd.DataFrame({"Open": [1.0]}), pd.DataFrame({"Open": [1.0]}), [], "2d", id="both-without-close"),
]


@pytest.mark.parametrize("first, second, history, period", HISTORY_CASES)
def test_history_fallback_and_filtering(install, first, second, history, period):
    ticker = one(install, last_price=612.34, previous_close=610.01, histories={"1d": first, "2d": second})
    payload = fin.fetch_ticker("VOO")  # a symbol with a price is never lost to a missing chart
    assert (payload["history"], payload["history_period"]) == (history, period)
    assert len(payload["history_times"]) == len(history)
    assert (payload["session_high"], payload["session_low"]) == ((max(history), min(history)) if history else (None, None))
    assert (payload["price"], payload["change"]) == (612.34, 2.33)
    assert ticker.calls == ([("1d", "5m")] if period == "1d" else [("1d", "5m"), ("2d", "5m")])


# --- history_times: one epoch second per close, dropped together with it ------------------------------------------------

def test_history_times_are_int_epoch_seconds_parallel_to_the_closes(install):
    one(install, histories={"1d": frame([1.0, 2.0, 3.0])})
    payload = fin.fetch_ticker("VOO")
    assert payload["history_times"] == [1_794_493_800, 1_794_494_100, 1_794_494_400]  # 2026-11-12 14:30Z, 5 minutes apart
    assert all(type(t) is int for t in payload["history_times"])


def test_a_dropped_bad_close_drops_its_time(install):
    one(install, histories={"1d": objects([10.0, float("nan"), -1.0, 0.0, 14.0, None, 16.0])})
    payload = fin.fetch_ticker("VOO")
    assert payload["history"] == [10.0, 14.0, 16.0]
    assert payload["history_times"] == times(0, 4, 6)


def test_the_two_day_fallback_takes_its_times_from_the_second_frame(install):
    second = pd.DataFrame({"Close": [7.0, 8.0, 9.0]}, index=STAMPS[100:103])
    one(install, histories={"1d": frame([5.0]), "2d": second})
    payload = fin.fetch_ticker("VOO")
    assert (payload["history"], payload["history_period"]) == ([7.0, 8.0, 9.0], "2d")
    assert payload["history_times"] == times(100, 101, 102)


def test_the_primary_period_times_are_kept_when_no_fallback_is_needed(install):
    second = pd.DataFrame({"Close": [7.0, 8.0]}, index=STAMPS[100:102])
    one(install, histories={"1d": frame([1.0, 2.0]), "2d": second})
    assert fin.fetch_ticker("VOO")["history_times"] == first_times(2)


def test_a_row_without_a_usable_time_is_dropped_with_its_close(install):
    index = pd.Index([STAMPS[0], pd.NaT, STAMPS[2], STAMPS[3]])
    one(install, histories={"1d": pd.DataFrame({"Close": [1.0, 2.0, 3.0, 4.0]}, index=index)})
    payload = fin.fetch_ticker("VOO")
    assert payload["history"] == [1.0, 3.0, 4.0] and payload["history_times"] == times(0, 2, 3)


def test_an_index_that_is_not_timestamps_leaves_no_history(install):
    one(install, histories={"1d": pd.DataFrame({"Close": [1.0, 2.0, 3.0]}), "2d": pd.DataFrame({"Close": [1.0, 2.0]})})
    payload = fin.fetch_ticker("VOO")
    assert payload["history"] == [] and payload["history_times"] == []
    assert payload["session_high"] is None


class _Stamp:
    def __init__(self, value):
        self.value = value

    def timestamp(self):
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


@pytest.mark.parametrize("value, expected", [
    (1_794_493_800.9, 1_794_493_800), (1_794_493_800, 1_794_493_800), (0, 0), (-5.5, -5),
    (float("nan"), None), (float("inf"), None), (True, None), ("12", None), (None, None),
    (ValueError("NaT"), None), (OverflowError("x"), None), (TypeError("x"), None),
])
def test_epoch_seconds_accepts_only_finite_numbers(value, expected):
    assert fin._epoch_seconds(_Stamp(value)) == expected


@pytest.mark.parametrize("stamp", [3, "2026-11-12", None, object()])
def test_epoch_seconds_of_a_non_timestamp_is_none(stamp):
    assert fin._epoch_seconds(stamp) is None


def test_empty_history_has_empty_times(install):
    one(install, histories={"1d": None, "2d": RuntimeError("x")})
    payload = fin.fetch_ticker("VOO")
    assert payload["history"] == [] and payload["history_times"] == []


# --- price validation and failures -------------------------------------------------------------------------------------

INVALID_PRICES = [None, float("nan"), float("inf"), float("-inf"), 0, 0.0, -1.0, -0.01, True, False, "abc", "", "nan",
                  "inf", [], object(), 10**400]


@pytest.mark.parametrize("field", ["last_price", "previous_close"])
@pytest.mark.parametrize("bad", INVALID_PRICES, ids=lambda v: type(v).__name__ + ":" + repr(v)[:12])
def test_an_invalid_price_is_ticker_unavailable_and_no_history_is_fetched(install, field, bad):
    ticker = one(install, histories={"1d": good_history()}, **{"last_price": 100.0, "previous_close": 99.0, field: bad})
    with pytest.raises(fin.TickerUnavailable, match=f"^{field} invalid$"):
        fin.fetch_ticker("VOO")
    assert ticker.calls == []


@pytest.mark.parametrize("field, value", [("last_price", "612.3"), ("previous_close", "610"), ("last_price", 612), ("previous_close", 610)])
def test_numeric_strings_and_integers_are_accepted_as_floats(install, field, value):
    one(install, histories={"1d": good_history()}, **{"last_price": 612.3, "previous_close": 610.0, field: value})
    payload = fin.fetch_ticker("VOO")
    assert isinstance(payload["price"], float) and isinstance(payload["prev_close"], float)
    assert payload["price"] == (612.3 if field == "previous_close" or value == "612.3" else 612.0)


def test_an_overflowing_change_is_ticker_unavailable(install):
    one(install, last_price=1.7e308, previous_close=1e-300, histories={"1d": good_history()})
    with pytest.raises(fin.TickerUnavailable, match="change not finite"):
        fin.fetch_ticker("VOO")


@pytest.mark.parametrize(
    "ticker, message",
    [
        (FakeTicker(fast_info=KeyError("lastPrice")), "fast_info failed: KeyError"),
        (FakeTicker(fast_info=requests.ConnectionError("down")), "fast_info failed: ConnectionError"),
        (FakeTicker(fast_info=Exception("generic")), "fast_info failed: Exception"),
        (FakeTicker(fast_info=AttributeError("x")), "fast_info failed: AttributeError"),
        (FakeTicker(last_price=KeyError("last_price")), "fast_info failed: KeyError"),
        (FakeTicker(previous_close=KeyError("previous_close")), "fast_info failed: KeyError"),
        (requests.ConnectionError("down"), "fast_info failed: ConnectionError"),  # the constructor itself raises
    ],
    ids=["info-key", "info-connection", "info-generic", "info-attribute", "last-price-read", "prev-close-read", "constructor"],
)
def test_any_failure_reading_fast_info_is_ticker_unavailable(install, ticker, message):
    install({"VOO": ticker})
    with pytest.raises(fin.TickerUnavailable, match=f"^{message}$"):
        fin.fetch_ticker("VOO")


@pytest.mark.parametrize("bad", [None, 5, ["VOO"], "voo", "", "A B", "ABCDEFGHIJKLM", "VOO\n", "VÖO"])
def test_a_malformed_symbol_is_a_value_error_before_any_fetch(install, bad):
    created = install({})
    with pytest.raises(ValueError):
        fin.fetch_ticker(bad)
    assert created == []


# --- get_finance ---------------------------------------------------------------------------------------------------------

def test_get_finance_returns_both_symbols_in_order(install):
    both_ok(install)
    result = fin.get_finance()
    assert result["errors"] == {} and list(result["tickers"]) == ["VOO", "SCHD"]
    assert (result["tickers"]["VOO"]["price"], result["tickers"]["SCHD"]["change"]) == (612.0, -1.5)


@pytest.mark.parametrize(
    "failing, outcome, reason",
    [
        ("VOO", FakeTicker(last_price=None), "last_price invalid"),
        ("SCHD", requests.ConnectionError("down"), "fast_info failed: ConnectionError"),
    ],
)
def test_one_symbol_failing_leaves_the_other_intact(install, failing, outcome, reason):
    other = "SCHD" if failing == "VOO" else "VOO"
    install({failing: outcome, other: FakeTicker(last_price=30.0, previous_close=29.0, histories={"1d": good_history()})})
    result = fin.get_finance()
    assert result["errors"] == {failing: reason} and list(result["tickers"]) == [other]
    assert result["tickers"][other]["change"] == 1.0


@pytest.mark.parametrize("failing, exc", [("VOO", ZeroDivisionError("x")), ("SCHD", KeyError("x"))])
def test_an_unexpected_error_in_one_symbol_is_isolated(install, monkeypatch, failing, exc):
    both_ok(install)
    real = fin.fetch_ticker

    def flaky(symbol):
        if symbol == failing:
            raise exc
        return real(symbol)

    monkeypatch.setattr(fin, "fetch_ticker", flaky)
    result = fin.get_finance()
    other = "SCHD" if failing == "VOO" else "VOO"
    assert result["errors"] == {failing: f"unexpected error: {type(exc).__name__}"} and list(result["tickers"]) == [other]


def test_get_finance_does_not_raise_when_every_symbol_fails(install):
    install({"VOO": RuntimeError("a"), "SCHD": FakeTicker(last_price=0, previous_close=1)})
    assert fin.get_finance() == {
        "tickers": {}, "errors": {"VOO": "fast_info failed: RuntimeError", "SCHD": "last_price invalid"},
    }


def test_a_malformed_symbol_fails_before_any_fetch(install):
    created = install({"VOO": FakeTicker(histories={"1d": good_history()})})
    with pytest.raises(ValueError, match="invalid symbol") as raised:
        fin.get_finance(["VOO", "bad symbol"])
    assert created == [] and "bad symbol" not in str(raised.value)


@pytest.mark.parametrize(
    "symbols, fetched",
    [(None, ["VOO", "SCHD"]), (["SCHD"], ["SCHD"]), ((s for s in ["SCHD", "VOO"]), ["SCHD", "VOO"]), ([], [])],
    ids=["default-is-tracked-in-order", "subset", "generator", "empty"],
)
def test_the_symbols_argument(install, symbols, fetched):
    created = install({s: FakeTicker(histories={"1d": good_history()}) for s in fin.TRACKED})
    result = fin.get_finance(symbols)
    assert created == fetched and list(result["tickers"]) == fetched and result["errors"] == {}


# --- logging (levels and logger only, never wording) ------------------------------------------------------------------

LOGGED = [
    pytest.param({"VOO": requests.ConnectionError("down")}, "get", id="constructor-raises"),
    pytest.param({"VOO": FakeTicker(fast_info=KeyError("x"))}, "get", id="fast-info-raises"),
    pytest.param({"VOO": FakeTicker(last_price=None)}, "get", id="price-none"),
    pytest.param({"VOO": FakeTicker(previous_close=True)}, "get", id="prev-bool"),
    pytest.param({"VOO": FakeTicker(last_price=1.7e308, previous_close=1e-300)}, "get", id="change-overflow"),
    pytest.param({"VOO": FakeTicker(histories={"1d": frame([5.0]), "2d": good_history()})}, "fetch", id="short-history"),
    pytest.param({"VOO": FakeTicker(histories={"1d": RuntimeError("boom"), "2d": good_history()})}, "fetch", id="history-raises"),
    pytest.param({"VOO": FakeTicker(histories={"1d": frame([1.0, 2.0, -3.0])})}, "fetch", id="dropped-closes"),
]


@pytest.mark.parametrize("tickers, how", LOGGED)
def test_failures_and_history_fallbacks_log_a_warning_from_core_finance(install, caplog, tickers, how):
    install(tickers)
    with caplog.at_level(logging.WARNING, logger="core.finance"):
        fin.get_finance(["VOO"]) if how == "get" else fin.fetch_ticker("VOO")
    assert any(r.name == "core.finance" and r.levelno >= logging.WARNING for r in caplog.records)


@pytest.mark.parametrize("scenario", ["both-ok", "exactly-two-points"])
def test_success_logs_nothing(install, caplog, scenario):
    if scenario == "both-ok":
        both_ok(install)
    else:
        one(install, histories={"1d": frame([1.0, 2.0])})
    with caplog.at_level(logging.DEBUG, logger="core.finance"):
        fin.get_finance() if scenario == "both-ok" else fin.fetch_ticker("VOO")
    assert caplog.records == []


# --- contract fixture (real VOO capture, taken by hand outside pytest) ------------------------------------------------

def load_fixture():
    return json.loads((FIXTURES / "yfinance_voo.json").read_text(encoding="utf-8"))


def test_yfinance_fixture_has_the_real_shape():
    data = load_fixture()
    assert set(data) >= {"last_price", "previous_close", "closes_1d"}
    for key in ("last_price", "previous_close"):
        assert isinstance(data[key], float) and 1 < data[key] < 10_000
    assert len(data["closes_1d"]) <= 78
    assert all(isinstance(c, float) and c > 0 for c in data["closes_1d"])


def test_yfinance_fixture_through_the_real_fetcher(install):
    data = load_fixture()
    histories = {"1d": frame(data["closes_1d"])}
    if "closes_2d" in data:
        histories["2d"] = frame(data["closes_2d"])
    one(install, last_price=data["last_price"], previous_close=data["previous_close"], histories=histories)
    payload = fin.fetch_ticker("VOO")
    # Fixture (captured after the close): last 696.0, prev close 694.82, a full 78-bar session, so no fallback.
    # change = 696.0 - 694.82 = 1.18; pct = 1.18 / 694.82 * 100 = 0.1698 (hand computed).
    assert payload == {
        "symbol": "VOO", "name": "VANGUARD S&P 500 ETF", "price": 696.0, "prev_close": 694.82, "change": 1.18,
        "change_pct": 0.1698, "history": data["closes_1d"], "history_times": first_times(78), "history_period": "1d",
        "session_high": 701.0800170898438, "session_low": 694.2965698242188,
    }
    assert len(payload["history"]) == 78


# --- property tests ---------------------------------------------------------------------------------------------------------

scalar_values = st.one_of(
    st.none(), st.booleans(), st.integers(min_value=-(10**6), max_value=10**6),
    st.floats(allow_nan=True, allow_infinity=True), st.floats(min_value=0.01, max_value=1e5),
    st.text(max_size=6), st.sampled_from(["612.3", "1e3", "nan", "inf", " 5 "]),
)
close_lists = st.lists(
    st.one_of(st.none(), st.booleans(), st.floats(allow_nan=True, allow_infinity=True), st.floats(0.01, 1e5)),
    max_size=12,
)


def _assert_valid_payload(payload):
    assert set(payload) == PAYLOAD_KEYS
    for key in ("price", "prev_close", "change", "change_pct"):
        assert math.isfinite(payload[key])
    assert payload["price"] > 0 and payload["prev_close"] > 0
    assert all(math.isfinite(c) and c > 0 for c in payload["history"])
    assert len(payload["history_times"]) == len(payload["history"])
    assert all(type(t) is int for t in payload["history_times"])
    assert payload["history_times"] == sorted(payload["history_times"])
    assert payload["history_period"] in {"1d", "2d"}
    if payload["history"]:
        assert payload["session_low"] <= payload["session_high"]
    else:
        assert payload["session_low"] is None and payload["session_high"] is None


@property_settings
@given(price=scalar_values, prev=scalar_values, first=close_lists, second=close_lists)
def test_property_fetch_ticker_raises_unavailable_or_returns_a_valid_payload(price, prev, first, second):
    ticker = FakeTicker(last_price=price, previous_close=prev, histories={"1d": objects(first), "2d": objects(second)})
    with mock.patch.object(fin.yf, "Ticker", lambda symbol: ticker):
        try:
            payload = fin.fetch_ticker("VOO")
        except fin.TickerUnavailable:
            return
    _assert_valid_payload(payload)


OUTCOMES = st.sampled_from(["ok", "bad-price", "ticker-raises", "info-raises", "history-raises", "no-history"])


def _fake_for(outcome):
    return {
        "ok": lambda: FakeTicker(histories={"1d": good_history()}),
        "bad-price": lambda: FakeTicker(last_price=float("nan")),
        "ticker-raises": lambda: RuntimeError("constructor"),
        "info-raises": lambda: FakeTicker(fast_info=KeyError("x")),
        "history-raises": lambda: FakeTicker(histories={"1d": RuntimeError("h"), "2d": RuntimeError("h")}),
        "no-history": lambda: FakeTicker(),
    }[outcome]()


@property_settings
@given(voo=OUTCOMES, schd=OUTCOMES)
def test_property_get_finance_never_raises(voo, schd):
    fakes = {"VOO": _fake_for(voo), "SCHD": _fake_for(schd)}

    def factory(symbol):
        if isinstance(fakes[symbol], BaseException):
            raise fakes[symbol]
        return fakes[symbol]

    with mock.patch.object(fin.yf, "Ticker", factory):
        result = fin.get_finance()
    assert set(result) == {"tickers", "errors"}
    assert set(result["tickers"]) | set(result["errors"]) == {"VOO", "SCHD"}
    assert not set(result["tickers"]) & set(result["errors"])
    for symbol, outcome in (("VOO", voo), ("SCHD", schd)):
        assert (symbol in result["errors"]) == (outcome in {"bad-price", "ticker-raises", "info-raises"})
    for payload in result["tickers"].values():
        _assert_valid_payload(payload)


# --- isolation ---------------------------------------------------------------------------------------------------------------

def test_core_finance_does_not_import_gui_or_server_code():
    code = (
        "import core.finance, sys; "
        "assert 'customtkinter' not in sys.modules; "
        "assert 'fastapi' not in sys.modules; "
        "assert not any(m == 'modules' or m.startswith('modules.') for m in sys.modules)"
    )
    result = children.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# --- symbols beyond the tracked ones (widget settings) -------------------------------------------------------------------

@pytest.mark.parametrize("symbol", ["AAPL", "BRK-B", "^GSPC", "EURUSD=X", "BF.B", "A", "ABCDEFGHIJKL", "0"])
def test_valid_symbols(symbol):
    assert fin.is_valid_symbol(symbol) is True


@pytest.mark.parametrize("symbol", ["aapl", "", "A B", "ABCDEFGHIJKLM", "A/B", "A\n", None, 3, b"AAPL"])
def test_invalid_symbols(symbol):
    assert fin.is_valid_symbol(symbol) is False


class NamedTicker(FakeTicker):
    def __init__(self, info, **kwargs):
        super().__init__(**kwargs)
        self._info = info
        self.info_reads = 0

    @property
    def info(self):
        self.info_reads += 1
        if isinstance(self._info, BaseException):
            raise self._info
        return self._info


@pytest.fixture(autouse=True)
def _forget_names():
    fin._NAMES.clear()
    yield
    fin._NAMES.clear()


def test_an_untracked_symbol_is_fetched_with_its_reported_name_and_the_name_is_remembered(install):
    ticker = NamedTicker({"shortName": " Apple Inc. "}, histories={"1d": good_history()})
    install({"AAPL": ticker})
    first = fin.fetch_ticker("AAPL")
    second = fin.fetch_ticker("AAPL")
    assert first["name"] == second["name"] == "APPLE INC." and first["symbol"] == "AAPL"
    assert ticker.info_reads == 1


@pytest.mark.parametrize(
    "info", [{}, {"shortName": ""}, {"shortName": 5}, {"shortName": "  "}, RuntimeError("x"), None],
    ids=["empty", "blank", "not-text", "spaces", "raises", "not-a-dict"],
)
def test_an_untracked_symbol_without_a_usable_name_is_named_by_its_symbol_and_retried_next_time(install, info):
    ticker = NamedTicker(info, histories={"1d": good_history()})
    install({"AAPL": ticker})
    assert fin.fetch_ticker("AAPL")["name"] == "AAPL" and "AAPL" not in fin._NAMES
    fin.fetch_ticker("AAPL")
    assert ticker.info_reads == 2


def test_a_long_reported_name_is_cut_and_long_name_is_the_fallback(install):
    install({"AAPL": NamedTicker({"longName": "x" * 100}, histories={"1d": good_history()})})
    assert fin.fetch_ticker("AAPL")["name"] == "X" * 60


def test_a_tracked_symbol_never_asks_for_its_name(install):
    ticker = NamedTicker(RuntimeError("no"), histories={"1d": good_history()})
    install({"VOO": ticker})
    assert fin.fetch_ticker("VOO")["name"] == fin.TRACKED["VOO"] and ticker.info_reads == 0


def test_get_finance_fetches_exactly_the_symbols_it_is_given(install):
    created = install({s: NamedTicker({}, histories={"1d": good_history()}) for s in ("AAPL", "MSFT", "VOO")})
    result = fin.get_finance(["MSFT", "AAPL"])
    assert created == ["MSFT", "AAPL"] and list(result["tickers"]) == ["MSFT", "AAPL"]
