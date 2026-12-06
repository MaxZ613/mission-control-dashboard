"""core/news.py: BBC World headlines from an RSS body (stdlib XML parser; untrusted input)."""

import json
import logging
import time
from pathlib import Path

import pytest
import requests
from helpers import FakeResponse, FakeWeb, TrickleServer
from hypothesis import given
from hypothesis import strategies as st

from core import news
from core.errors import SourceUnavailable
from core.news import NewsUnavailable, get_news, parse_feed

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "bbc_world.xml"


def feed(*items, extra=""):
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>t</title>" + extra + "".join(items)
            + "</channel></rss>").encode()


def item(title="A headline", link="https://example.com/a", date="Fri, 13 Nov 2026 18:36:57 GMT"):
    parts = []
    if title is not None:
        parts.append(f"<title>{title}</title>")
    if link is not None:
        parts.append(f"<link>{link}</link>")
    if date is not None:
        parts.append(f"<pubDate>{date}</pubDate>")
    return "<item>" + "".join(parts) + "</item>"


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb()
    monkeypatch.setattr(requests, "get", fake)
    return fake


def serve(web, content, status=200):
    response = FakeResponse(status, content=content)
    web.routes[news.FEED_URL] = response
    return response


# --- contract ------------------------------------------------------------------------------------------------------

def test_the_real_bbc_feed_fixture_parses_to_the_documented_shape(web):
    response = serve(web, FIXTURE.read_bytes())
    result = get_news()
    assert set(result) == {"headlines", "source"} and result["source"] == "BBC_WORLD"
    headlines = result["headlines"]
    assert len(headlines) == 5
    for headline in headlines:
        assert set(headline) == {"title", "link", "published_at"}
        assert headline["title"] == headline["title"].strip() and headline["title"]
        assert headline["link"].startswith("https://www.bbc.co.uk/")
        assert headline["published_at"].endswith("Z") and "T" in headline["published_at"]
    assert headlines[0]["title"] == "Why is Microsoft's outage lasting so long and will emails be lost?"
    assert headlines[0]["published_at"] == "2026-11-13T18:36:57Z"
    json.dumps(result, allow_nan=False)
    (url, kwargs), = web.calls
    assert url.startswith("https://") and kwargs["timeout"] == 10 and kwargs["headers"]["User-Agent"] and kwargs["stream"] is True
    assert response.closed  # the response is always closed


# --- parsing rules (V1's, plus the link and date fields) ------------------------------------------------------------

def test_only_the_first_15_items_are_considered_and_empty_titles_are_dropped_after_that():
    body = feed(*(item(f"Headline {n}") for n in range(20)))
    titles = [h["title"] for h in parse_feed(body)]
    assert titles == [f"Headline {n}" for n in range(15)]
    # V1 takes entries[:15] first and drops empty titles afterwards, so empties use up slots.
    body = feed(item(""), item("   "), item(None), *(item(f"H{n}") for n in range(20)))
    assert [h["title"] for h in parse_feed(body)] == [f"H{n}" for n in range(12)]


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("  padded  ", "padded"),
        ("Tom &amp; Jerry", "Tom & Jerry"),  # the parser's unescape
        ("Tom &amp;amp; Jerry", "Tom & Jerry"),  # V1's second unescape, after the parser's
        ("It&amp;#39;s", "It's"),
        ("<![CDATA[Tom &amp; Jerry]]>", "Tom & Jerry"),  # CDATA is not unescaped by the parser, only by V1's step
        ("&amp;nbsp;x", " x".strip()),  # stripped again after the second unescape
        ("Plain", "Plain"),
    ],
)
def test_titles_are_stripped_unescaped_twice_and_stripped_again(raw, expected):
    assert parse_feed(feed(item(raw)))[0]["title"] == expected


@pytest.mark.parametrize(
    "link, expected",
    [
        ("https://example.com/a?x=1&amp;y=2", "https://example.com/a?x=1&y=2"),
        ("  http://example.com/  ", "http://example.com/"),
        ("javascript:alert(1)", None),
        ("ftp://example.com/x", None),
        ("http://[::1", None),
        ("/relative/path", None),
        ("", None),
        (None, None),
    ],
)
def test_a_link_is_kept_only_when_it_is_an_http_url(link, expected):
    assert parse_feed(feed(item(link=link)))[0]["link"] == expected


@pytest.mark.parametrize(
    "date, expected",
    [
        ("Fri, 13 Nov 2026 18:36:57 GMT", "2026-11-13T18:36:57Z"),
        ("Fri, 13 Nov 2026 18:36:57 +0100", "2026-11-13T17:36:57Z"),  # converted to UTC
        ("Fri, 13 Nov 2026 18:36:57 -0500", "2026-11-13T23:36:57Z"),
        ("Fri, 13 Nov 2026 18:36:57 -0000", "2026-11-13T18:36:57Z"),  # no zone known: taken as UTC
        ("13 Nov 2026 18:36 GMT", "2026-11-13T18:36:00Z"),
        ("not a date", None),
        ("Fri, 99 Nov 2026 18:36:57 GMT", None),
        ("", None),
        (None, None),
    ],
)
def test_pubdate_becomes_iso_utc_with_z_or_null(date, expected):
    assert parse_feed(feed(item(date=date)))[0]["published_at"] == expected


# --- every way to fail ----------------------------------------------------------------------------------------------

def failing_cases():
    big = b"<!--" + b"x" * (news.MAX_BYTES + 10) + b"-->"
    return {
        "doctype": feed(item()).replace(b"<rss", b"<!DOCTYPE rss><rss", 1),
        "doctype in lower case": feed(item()).replace(b"<rss", b"<!doctype rss><rss", 1),
        "entity declaration": feed(item()).replace(b"<rss", b'<!ENTITY a "b"><rss', 1),
        "billion laughs": (b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
                           b"<rss><channel><item><title>&b;</title></item></channel></rss>"),
        "over the size cap": feed(item(), extra=big.decode()),
        "invalid xml": b"<rss><channel><item><title>x</item>",
        "not xml": b"just some text",
        "empty body": b"",
        "no items": feed(),
        "no item has a title": feed(item(""), item(None), item("  ")),
        "not utf-8": feed(item()).decode().encode("utf-16"),
        "html error page": b"<html><body>Service unavailable</body></html>",
    }


@pytest.mark.parametrize("name", list(failing_cases()))
def test_a_bad_body_raises_news_unavailable_and_closes_the_response(web, name):
    response = serve(web, failing_cases()[name])
    with pytest.raises(NewsUnavailable) as caught:
        get_news()
    assert isinstance(caught.value, SourceUnavailable) and str(caught.value)
    if name == "over the size cap":
        assert "too large" in str(caught.value)  # refused for its size, not merely because the cut-off body is not XML
    assert response.closed


def test_a_body_of_exactly_the_size_cap_is_accepted(web):
    empty = feed(item("Just fits"), extra="<!---->")
    body = feed(item("Just fits"), extra="<!--" + "x" * (news.MAX_BYTES - len(empty)) + "-->")
    assert len(body) == news.MAX_BYTES
    serve(web, body)
    assert get_news()["headlines"][0]["title"] == "Just fits"


def test_network_errors_http_errors_and_a_dropped_download_raise_news_unavailable(web):
    web.routes[news.FEED_URL] = requests.ConnectionError("boom with http://secret.example/?token=abc")
    with pytest.raises(NewsUnavailable) as caught:
        get_news()
    assert "abc" not in str(caught.value)  # only the exception type is reported

    response = serve(web, b"", status=503)
    with pytest.raises(NewsUnavailable, match="503"):
        get_news()
    assert response.closed

    class Dropped(FakeResponse):
        def iter_content(self, chunk_size=1):
            yield b"<rss>"
            raise requests.ConnectionError("reset")

    web.routes[news.FEED_URL] = dropped = Dropped(200)
    with pytest.raises(NewsUnavailable, match="download failed"):
        get_news()
    assert dropped.closed


def test_a_download_that_trickles_in_too_slowly_is_abandoned(web, monkeypatch):
    monkeypatch.setattr(news, "READ_DEADLINE_S", -1.0)  # already over by the first chunk
    serve(web, feed(item()))
    with pytest.raises(NewsUnavailable, match="slow"):
        get_news()


def test_failures_are_logged_nowhere_with_the_body_and_never_leak_it(web, caplog):
    serve(web, b"<rss>SECRET-BODY-TEXT")
    with caplog.at_level(logging.DEBUG, logger="core.news"):
        with pytest.raises(NewsUnavailable) as caught:
            get_news()
    assert "SECRET-BODY-TEXT" not in str(caught.value) + caplog.text


# --- property: arbitrary input never escapes the contract -------------------------------------------------------------

@given(st.binary(max_size=400))
def test_arbitrary_bytes_only_ever_raise_news_unavailable_and_results_are_strict_json(body):
    try:
        headlines = parse_feed(body)
    except NewsUnavailable:
        return
    assert 1 <= len(headlines) <= 15
    json.dumps(headlines, allow_nan=False).encode("utf-8")


XML_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="<&\x00"), max_size=30)


@given(st.lists(st.tuples(XML_TEXT, XML_TEXT, XML_TEXT), max_size=20))
def test_well_formed_feeds_with_arbitrary_field_text_never_break_the_contract(rows):
    body = feed(*(item(t, l, d) for t, l, d in rows))
    try:
        headlines = parse_feed(body)
    except NewsUnavailable:
        return
    assert len(headlines) <= 15
    for headline in headlines:
        assert headline["title"] and headline["title"] == headline["title"].strip()
        assert headline["link"] is None or headline["link"].startswith(("http://", "https://"))
        assert headline["published_at"] is None or headline["published_at"].endswith("Z")
    json.dumps(headlines, allow_nan=False).encode("utf-8")


def test_an_unexpected_parser_failure_is_news_unavailable(monkeypatch):
    monkeypatch.setattr(news.ET, "fromstring", lambda body, parser=None: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(NewsUnavailable, match="unexpected error: RuntimeError"):
        parse_feed(b"<rss/>")


# --- hostile XML: the guard and the parser must read the same characters -----------------------------------------------

BOMB = ('<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "EXPANDED">]>'
        "<rss><channel><item><title>&a;</title></item></channel></rss>")
CLEAN = feed(item("Fine"))


def hostile_cases():
    return {
        "utf-16-le with BOM": BOMB.encode("utf-16"),
        "utf-16-le without BOM": BOMB.encode("utf-16-le"),
        "utf-16-be without BOM": BOMB.encode("utf-16-be"),
        "utf-16-be with BOM": b"\xfe\xff" + BOMB.encode("utf-16-be"),
        "utf-32": BOMB.encode("utf-32"),
        "clean document in utf-16": CLEAN.decode().encode("utf-16-le"),
        "NUL byte inside a valid document": CLEAN.replace(b"Fine", b"Fi\x00ne"),
        "declared latin-1 with a non-ascii byte": b'<?xml version="1.0" encoding="ISO-8859-1"?><rss><channel><item><title>caf\xe9</title></item></channel></rss>',
    }


@pytest.mark.parametrize("name", list(hostile_cases()))
def test_hostile_encodings_are_refused_cleanly(name):
    with pytest.raises(NewsUnavailable) as caught:
        parse_feed(hostile_cases()[name])
    assert "unexpected" not in str(caught.value)  # a clean refusal, not an internal error


@pytest.mark.parametrize("declared", ["ISO-8859-1", "klingon", "UTF-16", "us-ascii"])
def test_a_declared_encoding_is_ignored_the_body_is_read_as_utf_8_and_never_an_internal_error(declared):
    body = f'<?xml version="1.0" encoding="{declared}"?><rss><channel><item><title>Fine</title></item></channel></rss>'.encode()
    assert parse_feed(body)[0]["title"] == "Fine"


def test_a_download_that_trickles_in_is_cut_off_by_the_wall_clock_not_only_between_big_chunks(monkeypatch):
    server = TrickleServer(gap_s=0.05)
    monkeypatch.setattr(news, "FEED_URL", server.url)
    monkeypatch.setattr(news, "READ_DEADLINE_S", 0.5)
    try:
        start = time.monotonic()
        with pytest.raises(NewsUnavailable, match="slow"):
            get_news()
        assert time.monotonic() - start < 3
    finally:
        server.close()
