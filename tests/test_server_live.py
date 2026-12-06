"""Opt-in live check of the whole server against the real APIs: DASHBOARD_LIVE_TESTS=1 pytest -m live"""

import os

import pytest
from fastapi.testclient import TestClient

import server

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DASHBOARD_LIVE_TESTS") != "1",
        reason="live tests are opt-in: set DASHBOARD_LIVE_TESTS=1",
    ),
]


def test_live_refresh_routes_and_health():
    app = server.create_app(start_refresher=False)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        weather = client.post("/api/weather/refresh")
        finance = client.post("/api/finance/refresh")
        assert weather.status_code == 200, weather.text
        assert finance.status_code == 200, finance.text
        assert weather.json()["fetched_at"].endswith("Z")
        assert finance.json()["tickers"]

        health = client.get("/api/health").json()
    assert health["caches"]["weather"]["has_data"] is True
    assert health["caches"]["finance"]["has_data"] is True
