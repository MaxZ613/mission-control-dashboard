"""Opt-in live check against the real BBC World feed: DASHBOARD_LIVE_TESTS=1 pytest -m live"""

import json
import os

import pytest

from core.news import get_news

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DASHBOARD_LIVE_TESTS") != "1",
        reason="live tests are opt-in: set DASHBOARD_LIVE_TESTS=1",
    ),
]


def test_live_get_news_shape():
    result = get_news()
    assert set(result) == {"headlines", "source"} and result["source"] == "BBC_WORLD"
    headlines = result["headlines"]
    assert 1 <= len(headlines) <= 15
    for headline in headlines:
        assert set(headline) == {"title", "link", "published_at"}
        assert isinstance(headline["title"], str) and headline["title"] == headline["title"].strip() and headline["title"]
        assert headline["link"] is None or headline["link"].startswith(("http://", "https://"))
        assert headline["published_at"] is None or headline["published_at"].endswith("Z")
    json.dumps(result, allow_nan=False)
