"""core/hn.py: Hacker News top stories (contract on real fixtures, field rules, partial failure, descriptions,
a property test with forced dangerous values, and a differential test against V1's description extractor)."""

import ast
import html
import json
import logging
import re
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
from _needs import needs_v1
import requests
from helpers import FakeResponse, FakeWeb, TrickleServer, patch_http
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core import hn, netutil
from core.errors import SourceUnavailable
from core.hn import HnUnavailable, extract_description, get_hn

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ROOT = FIXTURES.parent.parent
PUBLIC = "93.184.216.34"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def item_url(story_id):
    return f"{hn.FIREBASE}/item/{story_id}.json"


def make_web(ids, items, pages=None):
    """A FakeWeb serving the id list and, per id, an item (dict / None / exception / FakeResponse)."""
    web = FakeWeb({hn.TOP_URL: FakeResponse(200, body=ids)})
    for story_id, value in items.items():
        web.routes[item_url(story_id)] = value if isinstance(value, (FakeResponse, BaseException)) else FakeResponse(200, body=value)
    for url, value in (pages or {}).items():
        web.routes[url] = value
    return web


@pytest.fixture(autouse=True)
def _fresh_failure_log():
    hn._last_failure = None  # the partial-failure warning is logged once per change: start every test fresh


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    """Every name resolves to a public address, so no DNS is needed and the page fetch is allowed."""
    monkeypatch.setattr(netutil, "default_resolver", lambda host: [PUBLIC])


@pytest.fixture
def web(monkeypatch):
    holder = FakeWeb()
    patch_http(monkeypatch, holder)
    return holder


def one(web, item, extra=None):
    """get_hn() on a one-story list whose item is `item`; returns the story."""
    web.routes[hn.TOP_URL] = FakeResponse(200, body=[7])
    web.routes[item_url(7)] = FakeResponse(200, body=item)
    for url, value in (extra or {}).items():
        web.routes[url] = value
    return get_hn()["stories"][0]


# --- contract on the real fixtures ----------------------------------------------------------------------------------

def test_real_fixtures_give_the_documented_story_shape(web):
    ids = fixture("hn_topstories.json")
    story, ask, comment = fixture("hn_item_story.json"), fixture("hn_item_ask.json"), fixture("hn_item_comment.json")
    items = {ids[0]: story, ids[1]: ask, ids[2]: story, ids[3]: ask, ids[4]: story}
    pages = {story["url"]: FakeResponse(200, content=(FIXTURES / "page_with_og.html").read_bytes()),
             item_url(story["kids"][0]): FakeResponse(200, body=comment)}
    web.routes.update(make_web(ids, items, pages).routes)

    result = get_hn()
    assert set(result) == {"stories"}  # no errors: every story was built
    stories = result["stories"]
    assert [s["rank"] for s in stories] == [1, 2, 3, 4, 5] and [s["id"] for s in stories] == ids
    for s in stories:
        assert set(s) == {"id", "rank", "title", "score", "domain", "comments", "posted_at", "by", "description", "url", "hn_url"}
        assert s["hn_url"] == f"https://news.ycombinator.com/item?id={s['id']}"
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", s["posted_at"])
    with_url, without_url = stories[0], stories[1]
    assert with_url["url"] == story["url"] and with_url["domain"] == re.sub(r"^www\.", "", story["url"].split("/")[2].lower())
    assert with_url["description"].startswith("A handwritten page used by the Hacker News tests & its meta description")
    assert (without_url["url"], without_url["domain"]) == (without_url["hn_url"], "news.ycombinator.com")
    assert without_url["description"] == hn._from_html(ask["text"]) and len(without_url["description"]) > 15
    assert (with_url["score"], with_url["comments"], with_url["by"]) == (story["score"], story["descendants"], story["by"])
    json.dumps(result, allow_nan=False)
    assert web.calls[0][0] == hn.TOP_URL and web.calls[0][1]["timeout"] == 6
    assert all(kwargs["timeout"] == 4 for url, kwargs in web.calls if "/item/" in url and url.endswith(f"{ids[0]}.json"))


def test_only_the_first_five_ids_are_used(web):
    ids = list(range(100, 112))
    web.routes.update(make_web(ids, {i: {"title": f"t{i}"} for i in ids}).routes)
    assert [s["id"] for s in get_hn()["stories"]] == ids[:5]
    assert not any(str(i) in url for url in web.urls() for i in ids[5:])


# --- field rules (V1's defaults, made strict) ---------------------------------------------------------------------------

BAD = [None, True, False, float("nan"), float("inf"), -float("inf"), 2.5, "7", [7], {"a": 1}]


@pytest.mark.parametrize("field, key", [("score", "score"), ("descendants", "comments")])
@pytest.mark.parametrize(
    "value, expected",
    [(7, 7), (0, 0), (hn.MAX_COUNT, hn.MAX_COUNT), (hn.MAX_COUNT + 1, 0), (10**400, 0), (-1, 0), (-(10**20), 0)]
    + [(bad, 0) for bad in BAD],
    ids=lambda v: repr(v)[:20],
)
def test_counts_are_non_negative_ints_that_are_not_bools_else_zero(web, field, key, value, expected):
    assert one(web, {"title": "t", field: value})[key] == expected


def test_a_missing_count_is_zero_as_in_v1(web):
    story = one(web, {"title": "t"})
    assert (story["score"], story["comments"]) == (0, 0)


@pytest.mark.parametrize("value", [None, 5, True, ["x"], {"a": 1}, float("nan")])
def test_title_and_by_default_when_not_a_string(web, value):
    story = one(web, {"title": value, "by": value})
    assert (story["title"], story["by"]) == ("Untitled", "")


def test_an_empty_or_missing_title_follows_v1(web):
    assert one(web, {"title": "", "by": "bob"})["title"] == ""  # V1 only defaults a MISSING title
    assert one(web, {"by": "bob"})["title"] == "Untitled"


def test_a_lone_surrogate_in_a_string_is_replaced_so_the_response_can_be_encoded(web):
    story = one(web, {"title": "bad \ud800 title", "by": "\udfff", "url": "https://example.com/\ud800"})
    json.dumps(story, ensure_ascii=False, allow_nan=False).encode("utf-8")  # what FastAPI does
    assert "\ufffd" in story["title"]


@pytest.mark.parametrize(
    "url, domain, kept",
    [
        ("https://www.Example.COM/path", "example.com", True),
        ("https://WWW.example.com", "example.com", True),
        ("http://example.com:8080/x", "example.com:8080", True),  # V1: netloc.lower(), so the port stays
        ("https://sub.www.example.com/", "sub.www.example.com", True),
        ("https://wwwexample.com/", "wwwexample.com", True),
        ("https://user:pw@example.com/x", "example.com", True),  # credentials are never shown
        ("http:///nohost", "external", True),  # V1: "external" for an empty host
        ("javascript:alert(1)", "news.ycombinator.com", False),  # not http(s): treated as absent
        ("http://[::1", "news.ycombinator.com", False),  # unparseable
        ("JAVASCRIPT:alert(1)", "news.ycombinator.com", False),
        ("data:text/html,x", "news.ycombinator.com", False),
        ("ftp://example.com/x", "news.ycombinator.com", False),
        ("example.com/no-scheme", "news.ycombinator.com", False),
        ("", "news.ycombinator.com", False),
        (None, "news.ycombinator.com", False),
        (42, "news.ycombinator.com", False),
        (["https://example.com"], "news.ycombinator.com", False),
    ],
)
def test_domain_and_url_follow_v1_and_a_non_http_url_counts_as_absent(web, url, domain, kept):
    story = one(web, {"title": "t", "url": url})
    assert story["domain"] == domain
    assert story["url"] == (url if kept else story["hn_url"])
    assert story["hn_url"] == "https://news.ycombinator.com/item?id=7"


@pytest.mark.parametrize(
    "value, expected",
    [
        (1763000000, "2025-11-13T02:13:20Z"),
        (hn.TIME_MIN, "2000-01-01T00:00:00Z"),
        (hn.TIME_MAX, "2100-01-01T00:00:00Z"),
        (hn.TIME_MIN - 1, None),
        (hn.TIME_MAX + 1, None),
        (0, None),
        (-5, None),
        (10**30, None),
        (True, None),
        (1763000000.5, None),
        ("1763000000", None),
        (float("nan"), None),
        (None, None),
    ],
    ids=lambda v: repr(v)[:24],
)
def test_posted_at_is_iso_utc_for_a_sane_integer_time_else_null(web, value, expected):
    assert one(web, {"title": "t", "time": value})["posted_at"] == expected


def test_rank_is_the_position_on_hacker_news_even_when_an_earlier_story_failed(web):
    web.routes.update(make_web([1, 2, 3], {1: None, 2: {"title": "b"}, 3: {"title": "c"}}).routes)
    assert [(s["id"], s["rank"]) for s in get_hn()["stories"]] == [(2, 2), (3, 3)]


# --- failures --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "top",
    [
        ConnectionError("down"),
        FakeResponse(500),
        FakeResponse(200, body=ValueError("bad json")),
        FakeResponse(200, body={"not": "a list"}),
        FakeResponse(200, body=None),
        FakeResponse(200, body=[]),
        FakeResponse(200, body=[None, True, "x", -3, 0, 1.5]),  # nothing usable in the list
        FakeResponse(200, body=[10**400, 2**53]),  # ids a JavaScript client cannot read exactly
    ],
    ids=["network", "http-500", "bad-json", "object", "null", "empty-list", "no-usable-ids", "huge-ids"],
)
def test_an_unusable_id_list_raises_hn_unavailable(web, caplog, top):
    web.routes[hn.TOP_URL] = top
    with caplog.at_level(logging.DEBUG, logger="core.hn"):
        with pytest.raises(HnUnavailable) as caught:
            get_hn()
    assert isinstance(caught.value, SourceUnavailable) and str(caught.value)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]  # expected failures are not "unexpected"


BROKEN_ITEMS = [None, "text", [1], 5, ConnectionError("x"), FakeResponse(404), FakeResponse(200, body=ValueError("j")),
                {"id": 1, "deleted": True}, {"id": 1, "dead": True, "title": "x"},
                {"deleted": 1, "title": "x"}, {"dead": "yes", "title": "x"}]


def test_synthetic_null_deleted_and_dead_items_are_skipped(web):
    ids = [1, 2, 3, 4]
    web.routes.update(make_web(ids, {
        1: fixture("hn_item_synthetic_null.json"), 2: fixture("hn_item_synthetic_deleted.json"),
        3: fixture("hn_item_synthetic_dead.json"), 4: {"title": "alive"},
    }).routes)
    result = get_hn()
    assert [s["title"] for s in result["stories"]] == ["alive"]
    assert result["errors"] == "3 of 4 stories failed"


@pytest.mark.parametrize("broken", range(len(BROKEN_ITEMS)))
def test_one_broken_story_gives_the_good_ones_plus_errors(web, broken):
    web.routes.update(make_web([1, 2, 3, 4, 5], {1: {"title": "a"}, 2: BROKEN_ITEMS[broken], 3: {"title": "c"},
                                                  4: {"title": "d"}, 5: {"title": "e"}}).routes)
    result = get_hn()
    assert [s["title"] for s in result["stories"]] == ["a", "c", "d", "e"]
    assert result["errors"] == "1 of 5 stories failed"


def test_three_of_five_failing_returns_the_two_good_stories_and_says_so(web, caplog):
    web.routes.update(make_web([1, 2, 3, 4, 5], {1: {"title": "a"}, 2: None, 3: ConnectionError("x"), 4: {"title": "d"},
                                                 5: FakeResponse(500)}).routes)
    with caplog.at_level(logging.WARNING, logger="core.hn"):
        result = get_hn()
    assert [s["id"] for s in result["stories"]] == [1, 4]
    assert result["errors"] == "3 of 5 stories failed"
    assert any(r.name == "core.hn" and r.levelno == logging.WARNING for r in caplog.records)


def test_all_five_failing_raises_hn_unavailable(web):
    web.routes.update(make_web([1, 2, 3, 4, 5], {i: BROKEN_ITEMS[i] for i in range(1, 6)}).routes)
    with pytest.raises(HnUnavailable, match="no story"):
        get_hn()


def test_a_list_shorter_than_five_counts_only_the_ids_it_has(web):
    web.routes.update(make_web([1, 2], {1: {"title": "a"}, 2: None}).routes)
    assert get_hn()["errors"] == "1 of 2 stories failed"


# --- parallel fetching and deadlines -----------------------------------------------------------------------------------

def test_items_are_fetched_in_parallel_not_one_after_the_other(web):
    ids = [1, 2, 3, 4, 5]
    web.routes.update(make_web(ids, {}).routes)
    for i in ids:
        def slow(i=i):
            time.sleep(0.3)
            return FakeResponse(200, body={"title": f"t{i}"})
        web.routes[item_url(i)] = slow
    start = time.monotonic()
    assert len(get_hn()["stories"]) == 5
    assert time.monotonic() - start < 1.0  # five sequential fetches would take 1.5 s


def test_a_hung_item_fetch_is_a_failed_story_at_the_deadline_and_the_rest_are_kept(web, monkeypatch):
    monkeypatch.setattr(hn, "ITEMS_DEADLINE_S", 0.3)
    gate = threading.Event()
    web.routes.update(make_web([1, 2, 3], {1: {"title": "a"}, 3: {"title": "c"}}).routes)
    web.routes[item_url(2)] = lambda: (gate.wait(10), FakeResponse(200, body={"title": "b"}))[1]
    try:
        start = time.monotonic()
        result = get_hn()
        elapsed = time.monotonic() - start
    finally:
        gate.set()
    assert elapsed < 2.0
    assert [s["id"] for s in result["stories"]] == [1, 3] and result["errors"] == "1 of 3 stories failed"


def test_a_description_that_misses_the_overall_deadline_is_empty_and_never_fails_the_story(web, monkeypatch):
    monkeypatch.setattr(hn, "OVERALL_DEADLINE_S", 0.2)
    gate = threading.Event()
    story = {"title": "a", "url": "https://example.com/slow"}
    web.routes.update(make_web([1], {1: story}, {story["url"]: lambda: (gate.wait(10), FakeResponse(200))[1]}).routes)
    try:
        result = get_hn()
    finally:
        gate.set()
    assert result == {"stories": [{**result["stories"][0], "description": ""}]} and "errors" not in result
    assert result["stories"][0]["title"] == "a"


# --- the property: nothing but HnUnavailable, and always strict JSON ------------------------------------------------------

DANGEROUS = st.one_of(
    st.none(), st.booleans(), st.integers(), st.integers(min_value=10**300, max_value=10**400),
    st.floats(allow_nan=True, allow_infinity=True),
    st.sampled_from([float("nan"), float("inf"), -float("inf"), 2**53, -(2**63), "\ud800", "a\udfffb", "", "javascript:x",
                     "http://[::1", "https://u:p@e.example/", "<p>x</p>" * 40]),
    st.text(max_size=40), st.lists(st.integers() | st.none() | st.text(max_size=5), max_size=4),
    st.dictionaries(st.text(max_size=4), st.none() | st.integers(), max_size=3),
)
ITEM_KEYS = ["title", "score", "by", "descendants", "time", "url", "text", "kids", "type", "deleted", "dead", "id"]
ITEMS = st.one_of(DANGEROUS, st.fixed_dictionaries({}, optional={k: DANGEROUS for k in ITEM_KEYS}))


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ids=st.one_of(DANGEROUS, st.lists(DANGEROUS | st.integers(1, 9), max_size=7)), items=st.lists(ITEMS, min_size=7, max_size=7))
def test_get_hn_only_ever_raises_hn_unavailable_and_its_output_is_strict_json(ids, items):
    holder = FakeWeb({hn.TOP_URL: FakeResponse(200, body=ids)})
    for number in range(1, 10):
        holder.routes[item_url(number)] = FakeResponse(200, body=items[number % 7])
        holder.routes[item_url(number)].content = b"<meta name='description' content='a description that is long enough'>"
    with mock.patch.object(requests, "get", holder), mock.patch.object(requests.Session, "get", lambda self, url, **kw: holder(url, **kw)), mock.patch.object(netutil, "default_resolver", lambda host: [PUBLIC]):
        try:
            result = get_hn()
        except HnUnavailable:
            return
    json.dumps(result, allow_nan=False).encode("utf-8")  # strict: no NaN, encodable
    assert 1 <= len(result["stories"]) <= 5
    for story in result["stories"]:
        assert isinstance(story["score"], int) and not isinstance(story["score"], bool) and story["score"] >= 0
        assert story["url"].startswith(("http://", "https://"))


# --- descriptions: V1's three steps -------------------------------------------------------------------------------------

def page(content):
    return FakeResponse(200, content=content if isinstance(content, bytes) else content.encode())


URL = "https://example.com/post"
LONG = "word " * 40  # 200 characters once the trailing space is stripped


def meta(value, order="name-first", attr="name"):
    if order == "name-first":
        return f'<html><head><meta {attr}="description" content="{value}"></head>'
    return f'<html><head><meta content="{value}" {attr}="description"></head>'


@pytest.mark.parametrize(
    "story, pages, expected",
    [
        # 1. Ask / Show HN text: tags removed, entities decoded, whitespace collapsed
        ({"text": "<p>Is it   &quot;ok&quot; to ask?</p><p>Second   line</p>"}, {}, 'Is it "ok" to ask? Second line'),
        # the text wins over the page and the comment
        ({"text": "t" * 30, "url": URL, "kids": [9]}, {URL: page(meta("m" * 30)), item_url(9): FakeResponse(200, body={"text": "c" * 30})}, "t" * 30),
        # 2. the page's meta description, both attribute orders, and og:description
        ({"url": URL}, {URL: page(meta("A description of the page."))}, "A description of the page."),
        ({"url": URL}, {URL: page(meta("A description of the page.", "content-first"))}, "A description of the page."),
        ({"url": URL}, {URL: page(meta("An og description here.", attr="property").replace('"description"', '"og:description"'))}, "An og description here."),
        ({"url": URL}, {URL: page(meta("Fish &amp; chips  and   more"))}, "Fish & chips and more"),
        # 3. the first comment, when the page gives nothing
        ({"url": URL, "kids": [9, 10]}, {URL: page("<html>no meta here</html>"), item_url(9): FakeResponse(200, body={"text": "<i>First</i> comment text that is long"})},
         "First comment text that is long"),
        ({"kids": [9]}, {item_url(9): FakeResponse(200, body={"text": "A comment that is long enough."})}, "A comment that is long enough."),
        # nothing found
        ({}, {}, ""),
        ({"url": URL}, {URL: page("<html></html>")}, ""),
        ({"url": URL}, {URL: ConnectionError("down")}, ""),
        ({"url": URL}, {URL: page(b"")}, ""),
        ({"kids": [9]}, {item_url(9): FakeResponse(200, body=None)}, ""),
        ({"kids": [9]}, {item_url(9): FakeResponse(200, body={"deleted": True})}, ""),
        ({"kids": [9]}, {item_url(9): ConnectionError("x")}, ""),
        ({"kids": []}, {}, ""),
        ({"kids": "abc"}, {}, ""),
        ({"kids": [True]}, {}, ""),
        ({"text": 12345, "url": ["not", "a", "url"]}, {}, ""),  # V1 would crash the whole story here
        # the length rules: more than 15 characters to count
        ({"text": "x" * 15}, {}, ""),
        ({"text": "x" * 16}, {}, "x" * 16),
        ({"url": URL}, {URL: page(meta("y" * 15))}, ""),
        ({"url": URL}, {URL: page(meta("y" * 16))}, "y" * 16),
        ({"kids": [9]}, {item_url(9): FakeResponse(200, body={"text": "z" * 15})}, ""),
        # cut at 110 characters, "..." only when something was cut
        ({"text": "a" * 110}, {}, "a" * 110),
        ({"text": "a" * 111}, {}, "a" * 110 + "..."),
        ({"url": URL}, {URL: page(meta("b" * 200))}, "b" * 110 + "..."),
        # the cut is not stripped afterwards, as in V1
        ({"kids": [9]}, {item_url(9): FakeResponse(200, body={"text": LONG})}, ("word " * 40).strip()[:110] + "..."),
    ],
)
def test_description_branches(web, story, pages, expected):
    web.routes.update(pages)
    assert extract_description(story) == expected


def test_a_page_response_is_always_closed_and_only_the_first_32_kib_are_read(web):
    response = page(b"x" * 100_000)
    web.routes[URL] = response
    assert extract_description({"url": URL}) == ""
    assert response.closed
    ((_, kwargs),) = web.calls
    assert kwargs["timeout"] == 1.8 and kwargs["stream"] is True and kwargs["allow_redirects"] is False
    assert kwargs["headers"]["User-Agent"].startswith("Mozilla/5.0")


def test_a_page_on_a_private_host_is_never_requested_and_the_comment_is_used_instead(web, monkeypatch, caplog):
    monkeypatch.setattr(netutil, "default_resolver", lambda host: ["10.0.0.5"])
    web.routes[item_url(9)] = FakeResponse(200, body={"text": "The first comment is long enough."})
    with caplog.at_level(logging.WARNING, logger="core.netutil"):
        assert extract_description({"url": "https://intranet.example/?secret=1", "kids": [9]}) == "The first comment is long enough."
    assert web.urls() == [item_url(9)]  # the page was not fetched
    assert any("intranet.example" in r.getMessage() and "secret" not in r.getMessage() for r in caplog.records)


# --- differential: the V2 description equals V1's, except where V2 refuses a host -------------------------------------

def load_v1_extractor():
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_extract_story_description":
            namespace = {"re": re, "html": html, "requests": requests}
            exec(compile(ast.Module([node], []), "main.py", "exec"), namespace)  # noqa: S102 - V1's own function, never imported
            return namespace["_extract_story_description"]
    raise AssertionError("V1's _extract_story_description not found in main.py")


TEXTS = [None, "", "short", "x" * 16, "<p>Hello &amp; welcome,  friends of   the show!</p>" * 4, "é" * 200, "a <b>b</b> " * 30]
PAGES = [
    None, ConnectionError("down"), b"", b"<html>no meta</html>",
    meta("Name first description here").encode(), meta("Content first description here", "content-first").encode(),
    meta("og description is here ok", attr="property").replace('"description"', '"og:description"').encode(),
    meta("tiny").encode(), meta("Long &amp; wordy  " + "w" * 150).encode(), b"\xff\xfe<meta name='description' content='bytes that are bad'>",
    meta("x" * 16).encode() + b" " * 40000,
]
COMMENTS = [None, FakeResponse(200, body=None), FakeResponse(200, body={"text": "tiny"}), FakeResponse(200, body={"text": "<p>A reasonable   comment &amp; more</p>"}),
            FakeResponse(200, body={"text": "c" * 300}), FakeResponse(200, body={}), ConnectionError("x")]


def grid():
    for text in TEXTS:
        for has_url in (False, True):
            for page_body in PAGES if has_url else [None]:
                for kids in (None, [9]):
                    for comment in COMMENTS if kids else [None]:
                        story = {k: v for k, v in {"text": text, "url": URL if has_url else None, "kids": kids}.items() if v is not None}
                        pages = {URL: ConnectionError("down") if page_body is None or isinstance(page_body, BaseException) and False else page_body}
                        yield story, page_body, comment


def routes_for(story, page_body, comment):
    routes = {}
    if "url" in story:
        routes[URL] = page_body if isinstance(page_body, BaseException) or page_body is None else FakeResponse(200, content=page_body)
        if page_body is None:
            routes[URL] = ConnectionError("none")
    if "kids" in story:
        routes[item_url(9)] = comment if comment is not None else ConnectionError("no comment")
    return routes


@needs_v1
def test_the_description_equals_v1_on_a_grid_of_stories_page_bodies_and_comments(monkeypatch):
    v1 = load_v1_extractor()
    cases = 0
    for story, page_body, comment in grid():
        holder = FakeWeb(routes_for(story, page_body, comment))
        patch_http(monkeypatch, holder)
        expected = v1(None, dict(story))
        assert extract_description(dict(story)) == expected, (story, page_body, comment)
        cases += 1
    assert cases > 500


@needs_v1
@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.1.1", "169.254.169.254", "::1"])
def test_the_only_difference_from_v1_is_a_refused_page_host(monkeypatch, address):
    v1 = load_v1_extractor()
    story = {"url": URL, "kids": [9]}
    comment = FakeResponse(200, body={"text": "The comment that V1 would fall back to."})
    # V1 with the page unreachable (what a refusal amounts to) ...
    patch_http(monkeypatch, FakeWeb({URL: ConnectionError("x"), item_url(9): comment}))
    expected = v1(None, dict(story))
    # ... equals V2 with a page that WOULD have answered but whose host resolves to a non-public address.
    holder = FakeWeb({URL: page(meta("A description that must not be fetched")), item_url(9): comment})
    patch_http(monkeypatch, holder)
    monkeypatch.setattr(netutil, "default_resolver", lambda host: [address])
    assert extract_description(dict(story)) == expected == "The comment that V1 would fall back to."
    assert URL not in holder.urls()


def test_an_unexpected_internal_error_is_hn_unavailable_and_one_unbuildable_story_is_skipped(web, monkeypatch, caplog):
    web.routes.update(make_web([1, 2], {1: {"title": "a"}, 2: {"title": "b"}}).routes)
    real = hn._build_story
    monkeypatch.setattr(hn, "_build_story", lambda rank, *rest: (_ for _ in ()).throw(KeyError("x")) if rank == 1 else real(rank, *rest))
    with caplog.at_level(logging.WARNING, logger="core.hn"):
        result = get_hn()
    assert [s["id"] for s in result["stories"]] == [2] and result["errors"] == "1 of 2 stories failed"
    monkeypatch.setattr(hn, "_fetch_top_ids", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    with caplog.at_level(logging.ERROR, logger="core.hn"):
        with pytest.raises(HnUnavailable, match="unexpected error: RuntimeError"):
            get_hn()
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


def test_a_description_helper_that_blows_up_gives_an_empty_description(web, monkeypatch, caplog):
    monkeypatch.setattr(hn, "_comment_description", lambda kid: (_ for _ in ()).throw(RuntimeError("x")))
    with caplog.at_level(logging.WARNING, logger="core.hn"):
        assert extract_description({"kids": [1]}) == ""
    assert any(r.name == "core.hn" and r.levelno == logging.WARNING for r in caplog.records)


def test_the_largest_exactly_readable_id_is_accepted(web):
    web.routes.update(make_web([hn.MAX_COUNT], {hn.MAX_COUNT: {"title": "edge"}}).routes)
    assert get_hn()["stories"][0]["id"] == hn.MAX_COUNT


def test_a_trickling_page_server_cannot_hold_a_description_past_its_wall_clock_bound(monkeypatch):
    server = TrickleServer(gap_s=0.05)
    monkeypatch.setattr(netutil, "_is_public", lambda address: True)  # loopback stands in for a public host
    monkeypatch.setattr(hn, "PAGE_DEADLINE_S", 0.4)
    try:
        start = time.monotonic()
        assert extract_description({"url": server.url}) == ""  # one byte at a time: nothing to find
        assert time.monotonic() - start < 3
    finally:
        server.close()


def test_a_page_fetch_already_running_for_a_url_is_not_started_again_and_the_guard_is_released(monkeypatch):
    gate, entered, calls = threading.Event(), threading.Event(), []

    def slow(url):
        calls.append(url)
        entered.set()
        gate.wait(10)
        return "A description from the slow page."

    monkeypatch.setattr(hn, "_read_page_description", slow)
    first = []
    worker = threading.Thread(target=lambda: first.append(extract_description({"url": URL})), daemon=True)
    worker.start()
    try:
        assert entered.wait(3)
        assert extract_description({"url": URL}) == ""  # the same URL again, while the first is still running
        assert calls == [URL]  # no second fetch
    finally:
        gate.set()
    worker.join(3)
    assert first == ["A description from the slow page."]
    assert extract_description({"url": URL}) == "A description from the slow page."  # released: fetched again
    assert calls.count(URL) == 2


def test_ids_a_javascript_client_cannot_read_exactly_fail_even_when_their_items_exist(web):
    web.routes.update(make_web([10**400, hn.MAX_COUNT + 1, 5], {10**400: {"title": "a"}, hn.MAX_COUNT + 1: {"title": "b"},
                                                                  5: {"title": "ok"}}).routes)
    result = get_hn()
    assert [s["id"] for s in result["stories"]] == [5] and result["errors"] == "2 of 3 stories failed"
    assert all(str(10**400) not in url for url in web.urls())  # never even requested


# --- phase 2 review fix round: H6 (the partial-failure warning is logged once per change) ----------------------------------------------

def hn_warnings(caplog):
    return [r for r in caplog.records if r.name == "core.hn" and r.levelno == logging.WARNING]


def test_the_partial_failure_warning_is_logged_once_per_change_not_on_every_refresh(web, caplog):
    def refresh(failing):
        items = {i: (None if i in failing else {"title": f"t{i}"}) for i in range(1, 6)}
        web.routes.update(make_web([1, 2, 3, 4, 5], items).routes)
        return get_hn()

    with caplog.at_level(logging.INFO, logger="core.hn"):
        for _ in range(3):  # every minute while the same two stories keep failing
            assert refresh({2, 3})["errors"] == "2 of 5 stories failed"
        assert len(hn_warnings(caplog)) == 1
        refresh({2})  # a different message: warned
        assert len(hn_warnings(caplog)) == 2
        refresh(set())  # recovered: nothing to say
        assert len(hn_warnings(caplog)) == 2
        refresh({2})  # failing again after a recovery: a new episode
    assert len(hn_warnings(caplog)) == 3
