"""BBC World headlines for the V2 backend (the news ticker's data).

Ported from modules/global_news_ticker_module.py (_rss_worker_loop). V1 uses feedparser, which is not installed
in the V2 .venv, so this fetches the feed with requests and parses it with the standard library. The body is
untrusted input: it is size-capped, and a body with a DOCTYPE or ENTITY declaration is refused (entity-expansion
tricks), so the XML parser never sees one.
"""

import html
import logging
import xml.etree.ElementTree as ET
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

from core.cache import to_iso
from core.errors import SourceUnavailable
from core.netutil import read_limited

logger = logging.getLogger(__name__)

FEED_URL = "https://feeds.bbci.co.uk/news/world/rss.xml"  # V1 uses http://; https works (checked 2026-11-13)
SOURCE = "BBC_WORLD"
TIMEOUT_S = 10
READ_DEADLINE_S = 20.0  # wall-clock bound on the whole download (it can overrun by one socket timeout)
MAX_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 15
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
FORBIDDEN = ("<!doctype", "<!entity")


class NewsUnavailable(SourceUnavailable):
    """The feed could not be fetched or understood. str(exc) says why."""


def _download() -> bytes:
    try:
        response = requests.get(FEED_URL, timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT}, stream=True)
    except Exception as exc:  # noqa: BLE001
        raise NewsUnavailable(f"request failed: {type(exc).__name__}") from None
    try:
        if response.status_code != 200:
            raise NewsUnavailable(f"HTTP {response.status_code}")
        try:
            body, timed_out = read_limited(response, MAX_BYTES + 1, READ_DEADLINE_S)
        except Exception as exc:  # noqa: BLE001 - a dropped connection mid-download
            raise NewsUnavailable(f"download failed: {type(exc).__name__}") from None
        if len(body) > MAX_BYTES:
            raise NewsUnavailable("feed too large")
        if timed_out:
            raise NewsUnavailable("feed download too slow")
        return body
    finally:
        response.close()


def _parse_date(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    try:
        moment = parsedate_to_datetime(value.strip())
        if moment.tzinfo is None:  # "-0000": a time with no known zone; RSS dates are UTC in practice
            moment = moment.replace(tzinfo=timezone.utc)
        return to_iso(moment)
    except Exception:  # noqa: BLE001 - unparseable, or out of range
        return None


def _link(value: str | None) -> str | None:
    link = (value or "").strip()
    if not link:
        return None
    try:
        return link if urlsplit(link).scheme in ("http", "https") else None
    except ValueError:
        return None


def parse_feed(body: bytes) -> list[dict]:
    """The headlines in an RSS body: the first 15 <item>s with a non-empty title. Raises NewsUnavailable."""
    # The guard below and the XML parser must read the same characters. A NUL byte means UTF-16 / UTF-32 (whose
    # ASCII text is also "valid UTF-8" once the NULs are counted as characters), and the parser is told to read
    # UTF-8 whatever the document declares, so neither a declared encoding nor a BOM can hide a DOCTYPE from it.
    if b"\x00" in body:
        raise NewsUnavailable("feed is not UTF-8 text")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise NewsUnavailable("feed is not UTF-8") from None
    lowered = text.lower()
    if any(marker in lowered for marker in FORBIDDEN):
        raise NewsUnavailable("feed has a DOCTYPE or ENTITY declaration")
    try:
        root = ET.fromstring(body, parser=ET.XMLParser(encoding="utf-8"))
        items = []
        for item in root.iter("item"):
            items.append(item)
            if len(items) == MAX_ITEMS:
                break
        if not items:
            raise NewsUnavailable("no items in the feed")
        headlines = []
        for item in items:
            title = html.unescape((item.findtext("title") or "").strip()).strip()  # V1: unescape again, after the parser's
            if title:
                headlines.append({
                    "title": title,
                    "link": _link(item.findtext("link")),
                    "published_at": _parse_date(item.findtext("pubDate")),
                })
    except NewsUnavailable:
        raise
    except ET.ParseError:
        raise NewsUnavailable("invalid XML") from None
    except Exception as exc:  # noqa: BLE001 - the contract: nothing but NewsUnavailable gets out
        logger.warning("news: unexpected parse error: %s", type(exc).__name__)
        raise NewsUnavailable(f"unexpected error: {type(exc).__name__}") from None
    if not headlines:
        raise NewsUnavailable("no item has a title")
    return headlines


def get_news() -> dict:
    """{"headlines": [{title, link, published_at}], "source": "BBC_WORLD"}; raises NewsUnavailable on any failure."""
    return {"headlines": parse_feed(_download()), "source": SOURCE}
