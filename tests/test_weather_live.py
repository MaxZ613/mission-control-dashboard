"""Opt-in live check against the real APIs: DASHBOARD_LIVE_TESTS=1 pytest -m live"""

import os

import pytest

from core import weather as w

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DASHBOARD_LIVE_TESTS") != "1",
        reason="live tests are opt-in: set DASHBOARD_LIVE_TESTS=1",
    ),
]


def test_live_get_weather_shape_and_ranges():
    result = w.get_weather()
    assert set(result) == {"temperature", "windspeed", "condition_text", "weathercode", "source"}
    assert result["source"] in {w.SOURCE_METAR, w.SOURCE_OPEN_METEO}
    assert -60 < result["temperature"] < 130
    assert 0 <= result["windspeed"] < 200
    assert isinstance(result["condition_text"], str) and result["condition_text"]
    assert result["weathercode"] is None or isinstance(result["weathercode"], int)
