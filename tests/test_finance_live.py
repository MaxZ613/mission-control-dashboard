"""Opt-in live check against the real yfinance API: DASHBOARD_LIVE_TESTS=1 pytest -m live"""

import math
import os

import pytest

from core import finance as fin

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DASHBOARD_LIVE_TESTS") != "1",
        reason="live tests are opt-in: set DASHBOARD_LIVE_TESTS=1",
    ),
]


def test_live_get_finance_shape_and_ranges():
    result = fin.get_finance()
    assert set(result) == {"tickers", "errors"}
    for symbol in fin.TRACKED:
        # Either the symbol is present, or the errors explain why it is not.
        assert (symbol in result["tickers"]) != (symbol in result["errors"])
    assert result["tickers"], f"no symbol fetched: {result['errors']}"

    for symbol, payload in result["tickers"].items():
        assert payload["symbol"] == symbol
        assert payload["name"] == fin.TRACKED[symbol]
        assert 1 < payload["price"] < 10_000
        assert 1 < payload["prev_close"] < 10_000
        assert math.isfinite(payload["change"]) and math.isfinite(payload["change_pct"])
        assert len(payload["history"]) <= 200
        assert payload["history_period"] in {fin.PRIMARY_PERIOD, fin.FALLBACK_PERIOD}
        if payload["history"]:
            assert payload["session_low"] <= payload["session_high"]
        else:
            assert payload["session_low"] is None and payload["session_high"] is None
