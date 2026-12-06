"""Network helpers for the V2 sources: bounded parallel calls and a guarded GET for URLs a stranger chose.

`run_parallel` runs a function over items on daemon threads with one overall deadline.
`safe_get` fetches a URL only if it is a public http(s) address, re-checking every redirect hop.
Stdlib + requests only.
"""

import collections
import http.cookiejar
import ipaddress
import logging
import socket
import threading
import time
from collections.abc import Callable, Sequence
from urllib.parse import urljoin, urlsplit

import requests

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 3
RECENT_REFUSALS = 32  # how many refused (host, reason) pairs are remembered, so a repeat is not logged every refresh
READ_PIECE_BYTES = 4096
# Special IPv6 ranges that `is_global` still lets through: IPv4-compatible (::/96), NAT64 (64:ff9b::/96 and
# 64:ff9b:1::/48, which can embed 169.254.169.254) and site-local (fec0::/10).
EXTRA_REFUSED_V6 = tuple(ipaddress.ip_network(n) for n in ("::/96", "64:ff9b::/96", "64:ff9b:1::/48", "fec0::/10"))
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def run_parallel(fn: Callable, items: Sequence, deadline_s: float) -> list[tuple[bool, object]]:
    """Call fn(item) for every item at the same time and return one (ok, value) per item, in order.

    ok is False, and value the exception, when fn raised; it is also False (value a TimeoutError) for an item
    that has not finished when `deadline_s` seconds have passed since the call began. The call then returns
    without waiting for it.

    The workers are daemon threads on purpose: a ThreadPoolExecutor's workers are joined at interpreter exit,
    so one hung request would stall shutdown. An abandoned worker keeps running until its own timeout and its
    late result is thrown away.
    """
    if deadline_s <= 0:  # no time at all: start nothing, everything has timed out
        return [(False, TimeoutError("no time left")) for _ in items]
    slots: list[tuple[bool, object] | None] = [None] * len(items)

    def work(index: int, item) -> None:
        try:
            result: tuple[bool, object] = (True, fn(item))
        except Exception as exc:  # noqa: BLE001 - reported through the result
            result = (False, exc)
        slots[index] = result  # a single list-slot store: atomic

    threads = [
        threading.Thread(target=work, args=(index, item), name=f"parallel-{index}", daemon=True)
        for index, item in enumerate(items)
    ]
    end = time.monotonic() + deadline_s
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
    return [slot if slot is not None else (False, TimeoutError(f"not finished after {deadline_s:g}s")) for slot in slots]


_logged_lock = threading.Lock()
_logged_refusals: collections.OrderedDict = collections.OrderedDict()


def _log_refusal(host: str, reason: str) -> None:
    """One WARNING the first time a (host, reason) is refused; a repeat (the same story is re-fetched every minute)
    stays quiet until it has dropped out of the last RECENT_REFUSALS."""
    key = (host, reason)
    with _logged_lock:
        if key in _logged_refusals:
            _logged_refusals.move_to_end(key)
            return
        _logged_refusals[key] = True
        while len(_logged_refusals) > RECENT_REFUSALS:
            _logged_refusals.popitem(last=False)
    logger.warning("refused to fetch %s: %s", host, reason)


class Refused(Exception):
    """safe_get will not fetch this URL. str(exc) is a short reason that never contains the URL."""


def default_resolver(host: str) -> list[str]:
    """Every IP address the name resolves to (tests inject their own, so no DNS happens)."""
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 is loopback, however it is written
    if isinstance(ip, ipaddress.IPv6Address) and any(ip in network for network in EXTRA_REFUSED_V6):
        return False
    return ip.is_global


def _check(url: str, resolver: Callable[[str], list[str]]) -> None:
    """Raise Refused unless `url` is http(s), has a host and no credentials, and every address of the host is global."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise Refused("malformed URL") from None
    if parts.scheme not in ("http", "https"):
        raise Refused("scheme is not http or https")
    if not host:
        raise Refused("no host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise Refused("credentials in the URL")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        addresses = [host]  # an IP literal: check it as it is
    except ValueError:
        try:
            addresses = resolver(host)
        except Exception:  # noqa: BLE001 - any resolver failure means we cannot vouch for the host
            raise Refused("host did not resolve") from None
    if not addresses:
        raise Refused("host did not resolve")
    if not all(_is_public(address) for address in addresses):
        raise Refused("host is not a public address")


def safe_get(
    url: str,
    *,
    timeout: float,
    headers: dict | None = None,
    resolver: Callable[[str], list[str]] | None = None,
) -> requests.Response:
    """GET `url` (streamed; the caller closes the response) or raise Refused.

    Only public http(s) hosts: the host is resolved here and refused if ANY address it resolves to is not global
    (loopback, private, link-local, reserved, ...; IP-literal hosts and IPv4-mapped IPv6 are checked too).
    Redirects are followed by us, at most MAX_REDIRECTS of them, with the same checks on every hop. A refusal
    logs a WARNING that names the host only (never the path or query).

    Known limit (accepted): the name is resolved here and again by `requests` when it connects, and a hostile DNS
    server can answer differently the second time (DNS rebinding). This is a guard against the plain cases
    (a submitter pointing a story at localhost, the LAN or the cloud metadata address), not a full SSRF defense.
    """
    resolve = resolver or default_resolver
    current = url
    session = _session()  # one session for all hops of this call
    handed_over = False
    try:
        for hop in range(MAX_REDIRECTS + 1):
            try:
                _check(current, resolve)
            except Refused as exc:
                _log_refusal(_host_for_log(current), str(exc))
                raise
            response = session.get(current, timeout=timeout, headers=headers, stream=True, allow_redirects=False)
            location = response.headers.get("Location")
            if response.status_code not in REDIRECT_STATUSES or not location:
                _close_session_with(response, session)  # the caller still reads the streamed body: closed with it
                handed_over = True
                return response
            response.close()
            if hop == MAX_REDIRECTS:
                _log_refusal(_host_for_log(current), "too many redirects")
                raise Refused("too many redirects")
            current = urljoin(current, location)
        raise AssertionError("unreachable")  # pragma: no cover - the loop always returns or raises
    finally:
        if not handed_over:  # a refusal, an error or an exhausted redirect chain: nothing is left to read
            session.close()


def _close_session_with(response, session) -> None:
    """Make response.close() also close the session that made it (a streamed body needs the session until then)."""
    original = response.close

    def close():
        try:
            original()
        finally:
            session.close()

    response.close = close


def _session() -> requests.Session:
    """A session that ignores HTTP_PROXY / HTTPS_PROXY / NO_PROXY and system proxy settings: the address we
    checked must be the one we connect to. (If a proxy is ever needed, that is a deliberate decision.)"""
    session = requests.Session()
    session.trust_env = False  # no proxy environment: the connection is the one we mean
    # One session serves all redirect hops, so a third-party host must not be able to set a cookie for a later hop:
    # a policy that accepts (and returns) cookies for no domain at all.
    session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    return session


def read_limited(response, limit: int, deadline_s: float) -> tuple[bytes, bool]:
    """Read at most `limit` bytes of a streamed response in small pieces, stopping at the end of the body, at
    `limit`, or once `deadline_s` seconds have passed. Returns (data, timed_out).

    Unlike iter_content(big_chunk), a piece is whatever has arrived (urllib3 read1), so a server that trickles
    one byte at a time cannot keep us past the deadline by more than one socket timeout. Responses without a raw
    stream (test fakes) are read with iter_content in the same small pieces.
    """
    end = time.monotonic() + deadline_s
    data = bytearray()
    raw = getattr(response, "raw", None)
    read1 = getattr(raw, "read1", None)
    if callable(read1):
        pieces = iter(lambda: read1(READ_PIECE_BYTES, decode_content=True), b"")
    else:
        pieces = response.iter_content(READ_PIECE_BYTES)
    for piece in pieces:
        data += piece
        if len(data) >= limit:
            return bytes(data[:limit]), False
        if time.monotonic() >= end:
            return bytes(data), True
    return bytes(data), False


def _host_for_log(url: str) -> str:
    try:
        return urlsplit(url).hostname or "(no host)"
    except ValueError:
        return "(malformed URL)"
