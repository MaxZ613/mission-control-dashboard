"""Opt-in live check of the real pipeline.log through the route: DASHBOARD_LIVE_TESTS=1 pytest -m live

The file holds real activity text, so this asserts shape and counts only, through booleans, so that a failure message
can never contain an entry."""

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


def test_live_pipeline_log_route_shape_only():
    with TestClient(server.create_app(start_refresher=False), base_url="http://127.0.0.1") as client:
        response = client.get("/api/pipeline-log?limit=500")
    body = response.json()
    assert response.status_code == 200
    assert set(body) == {"entries", "total", "max_buffer", "file_found", "truncated", "read_at", "error"}
    assert isinstance(body["file_found"], bool) and body["max_buffer"] == 100
    ok_entries = all(
        set(e) == {"raw", "time", "tags", "message"} and isinstance(e["tags"], list) and len(e["raw"]) <= 2001
        for e in body["entries"]
    )
    assert ok_entries
    assert len(body["entries"]) <= 500 and body["total"] >= len(body["entries"])
    assert body["error"] is None or body["error"].startswith("read failed")
