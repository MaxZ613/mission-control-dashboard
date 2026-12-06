"""Opt-in live check against the real Hacker News API: DASHBOARD_LIVE_TESTS=1 pytest -m live"""

import json
import os

import pytest

from core.hn import get_hn

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("DASHBOARD_LIVE_TESTS") != "1",
        reason="live tests are opt-in: set DASHBOARD_LIVE_TESTS=1",
    ),
]


def test_live_get_hn_shape():
    result = get_hn()
    assert set(result) <= {"stories", "errors"}
    stories = result["stories"]
    assert 1 <= len(stories) <= 5
    for story in stories:
        assert set(story) == {"id", "rank", "title", "score", "domain", "comments", "posted_at", "by", "description", "url", "hn_url"}
        assert isinstance(story["id"], int) and 1 <= story["rank"] <= 5
        assert isinstance(story["title"], str) and story["title"]
        assert story["score"] >= 0 and story["comments"] >= 0
        assert story["url"].startswith(("http://", "https://")) and story["hn_url"].startswith("https://news.ycombinator.com/item?id=")
        assert story["posted_at"] is None or story["posted_at"].endswith("Z")
        assert isinstance(story["description"], str) and len(story["description"]) <= 113
    json.dumps(result, allow_nan=False)
