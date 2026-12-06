"""Hacker News top stories for the V2 backend.

Ported from main.py (fetch_external_data, the "Fetch Hacker News" block, and _extract_story_description).
V1 fetches everything one request at a time; here the story items, and then their descriptions, are fetched in
parallel on daemon threads under one overall deadline. The only fetch of a URL a stranger chose (the article
page, for its meta description) goes through core.netutil.safe_get.
"""

import html
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests

from core.cache import to_iso
from core.errors import SourceUnavailable
from core.netutil import Refused, read_limited, run_parallel, safe_get

logger = logging.getLogger(__name__)

FIREBASE = "https://hacker-news.firebaseio.com/v0"
TOP_URL = f"{FIREBASE}/topstories.json"
THREAD_URL = "https://news.ycombinator.com/item?id={id}"
HN_DOMAIN = "news.ycombinator.com"
TOP_N = 5
TOP_TIMEOUT_S = 6
ITEM_TIMEOUT_S = 4
ITEMS_DEADLINE_S = 6.0  # all item fetches together, in parallel (each also has its own 4 s request timeout)
OVERALL_DEADLINE_S = 20.0  # the whole of get_hn()
PAGE_TIMEOUT_S = 1.8
PAGE_DEADLINE_S = 3.0  # wall-clock bound on reading one page (a server may trickle bytes)
COMMENT_TIMEOUT_S = 1.2
PAGE_READ_BYTES = 32768
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
DESCRIPTION_MAX = 110
DESCRIPTION_MIN = 15  # a snippet must be longer than this
MAX_COUNT = 2**53 - 1  # the largest integer a JavaScript client reads exactly
TIME_MIN = 946_684_800  # 2000-01-01 UTC
TIME_MAX = 4_102_444_800  # 2100-01-01 UTC
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

_META_RE = re.compile(
    r'<meta[^>]+(?:name|property)=[\x22\x27](?:description|og:description)[\x22\x27][^>]+content=[\x22\x27]([^\x22\x27]+)[\x22\x27]|'
    r'<meta[^>]+content=[\x22\x27]([^\x22\x27]+)[\x22\x27][^>]+(?:name|property)=[\x22\x27](?:description|og:description)[\x22\x27]',
    re.I,
)
_page_lock = threading.Lock()
_pages_in_flight: set[str] = set()  # URLs whose page is being fetched right now (by any refresh)
_TAG_RE = re.compile(r"<[^>]+>")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


_last_failure: str | None = None  # the last partial-failure message that was logged


class HnUnavailable(SourceUnavailable):
    """The top stories could not be fetched, or no story could be built. str(exc) says why."""


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value: str) -> str:
    """Make a string safe to send as UTF-8 (a JSON "\\ud800" escape gives a lone surrogate that cannot be encoded)."""
    return _SURROGATE_RE.sub("�", value)


def _count(value) -> int:
    return value if _is_int(value) and 0 <= value <= MAX_COUNT else 0


def _posted_at(value) -> str | None:
    if not _is_int(value) or not TIME_MIN <= value <= TIME_MAX:
        return None
    return to_iso(EPOCH + timedelta(seconds=value))


def _valid_url(value) -> str | None:
    """The story's URL if it is a usable http(s) URL (the frontend opens it in a browser), else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        scheme = urlsplit(value).scheme
    except ValueError:
        return None
    return _text(value) if scheme in ("http", "https") else None


def _domain(url: str) -> str:
    host = urlsplit(url).netloc.lower().rsplit("@", 1)[-1]  # no credentials in what is shown (url was validated)
    if host.startswith("www."):
        host = host[4:]
    return host or "external"


def _shorten(clean: str) -> str | None:
    """V1's length rule: longer than 15 characters to count; cut at 110 characters and add "..." if it was longer."""
    if len(clean) > DESCRIPTION_MIN:
        return clean[:DESCRIPTION_MAX] + ("..." if len(clean) > DESCRIPTION_MAX else "")
    return None


def _from_html(raw: str) -> str | None:
    """Ask/Show HN and comment text: strip entities and tags, collapse whitespace (V1 steps 1 and 3)."""
    return _shorten(" ".join(_TAG_RE.sub(" ", html.unescape(raw)).split()).strip())


def _page_description(url: str) -> str:
    """The page's meta / og description, or "" (V1 step 2). A refused host, an error or no match all give ""."""
    with _page_lock:
        if url in _pages_in_flight:  # an earlier fetch (maybe abandoned at its deadline) is still running
            return ""
        _pages_in_flight.add(url)
    try:
        return _read_page_description(url)
    finally:
        with _page_lock:
            _pages_in_flight.discard(url)


def _read_page_description(url: str) -> str:
    try:
        response = safe_get(url, timeout=PAGE_TIMEOUT_S, headers={"User-Agent": USER_AGENT})
    except Refused:
        return ""  # safe_get already logged the host
    except Exception:  # noqa: BLE001 - a page problem never fails the story
        return ""
    try:
        data, _ = read_limited(response, PAGE_READ_BYTES, PAGE_DEADLINE_S)  # a late page: what arrived so far
        if not data:
            return ""
        chunk = data.decode("utf-8", errors="ignore")
        match = _META_RE.search(chunk)
        if match:
            short = _shorten(" ".join(html.unescape(match.group(1) or match.group(2) or "").split()).strip())
            if short:
                return short
    except Exception:  # noqa: BLE001 - empty body, bad decode, ...
        pass
    finally:
        response.close()  # V1 leaks the streamed response
    return ""


def _comment_description(kid) -> str:
    """The text of the first comment (V1 step 3), or ""."""
    if not _is_int(kid):
        return ""
    try:
        comment = requests.get(f"{FIREBASE}/item/{kid}.json", timeout=COMMENT_TIMEOUT_S).json()
        if comment and comment.get("text"):
            return _from_html(comment["text"]) or ""
    except Exception:  # noqa: BLE001
        pass
    return ""


def extract_description(story: dict) -> str:
    """A concise one-line description for a story, never raising: Ask/Show HN text, else the page's meta
    description, else the first comment, else "" (V1's three steps, in the same order)."""
    try:
        text = story.get("text")
        if text and isinstance(text, str):
            short = _from_html(text)
            if short:
                return _text(short)
        url = _valid_url(story.get("url"))
        if url:
            described = _page_description(url)
            if described:
                return _text(described)
        kids = story.get("kids")
        if kids and isinstance(kids, list):
            return _text(_comment_description(kids[0]))
    except Exception:  # noqa: BLE001 - the description is optional
        logger.warning("hn: description extraction failed", exc_info=True)
    return ""


def _fetch_item(story_id: int) -> dict:
    response = requests.get(f"{FIREBASE}/item/{story_id}.json", timeout=ITEM_TIMEOUT_S)
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    item = response.json()
    if not isinstance(item, dict):
        raise ValueError("item is not an object")
    if item.get("deleted") or item.get("dead"):
        raise ValueError("deleted or dead")
    return item


def _build_story(rank: int, story_id: int, item: dict, description: str) -> dict:
    title, by = item.get("title"), item.get("by")
    thread = THREAD_URL.format(id=story_id)
    url = _valid_url(item.get("url"))
    return {
        "id": story_id,
        "rank": rank,
        "title": _text(title) if isinstance(title, str) else "Untitled",
        "score": _count(item.get("score")),
        "domain": _domain(url) if url else HN_DOMAIN,
        "comments": _count(item.get("descendants")),
        "posted_at": _posted_at(item.get("time")),
        "by": _text(by) if isinstance(by, str) else "",
        "description": description,
        "url": url or thread,
        "hn_url": thread,
    }


def _fetch_top_ids() -> list:
    try:
        response = requests.get(TOP_URL, timeout=TOP_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        raise HnUnavailable(f"request failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise HnUnavailable(f"HTTP {response.status_code}")
    try:
        ids = response.json()
    except Exception:  # noqa: BLE001
        raise HnUnavailable("invalid JSON") from None
    if not isinstance(ids, list):
        raise HnUnavailable("unexpected body (not a list)")
    return ids[:TOP_N]


def get_hn() -> dict:
    """The top 5 Hacker News stories: {"stories": [...]}, plus "errors": "<n> of <m> stories failed" when some
    stories could not be built (the Refresher stores that with set_partial, so the entry is stale with that error).

    Raises HnUnavailable when the list cannot be fetched or no story could be built; never anything else.
    """
    started = time.monotonic()
    try:
        ids = _fetch_top_ids()
        usable = [(rank, story_id) for rank, story_id in enumerate(ids, start=1) if _is_int(story_id) and 0 < story_id <= MAX_COUNT]
        fetched = run_parallel(_fetch_item, [story_id for _, story_id in usable], ITEMS_DEADLINE_S)
        items = [(rank, story_id, value) for (rank, story_id), (ok, value) in zip(usable, fetched, strict=True) if ok]
        remaining = max(0.0, OVERALL_DEADLINE_S - (time.monotonic() - started))
        described = run_parallel(extract_description, [item for _, _, item in items], remaining)
        stories = []
        for (rank, story_id, item), (ok, description) in zip(items, described, strict=True):
            try:
                stories.append(_build_story(rank, story_id, item, description if ok and isinstance(description, str) else ""))
            except Exception:  # noqa: BLE001 - one odd story must not lose the others
                logger.warning("hn: story %s could not be built", story_id, exc_info=True)
    except HnUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - the contract: nothing but HnUnavailable gets out
        logger.exception("hn: unexpected error")
        raise HnUnavailable(f"unexpected error: {type(exc).__name__}") from None
    if not stories:
        raise HnUnavailable("no story could be built")
    failed = len(ids) - len(stories)
    result: dict = {"stories": stories}
    global _last_failure
    if failed:
        message = f"{failed} of {len(ids)} stories failed"
        if message != _last_failure:  # once per change, not on every refresh while the condition holds
            logger.warning("hn: %s", message)
        _last_failure = message
        result["errors"] = message
    else:
        _last_failure = None
    return result
