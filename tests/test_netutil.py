"""core/netutil.py: run_parallel (daemon threads, one deadline) and safe_get (public http(s) hosts only)."""

import logging
import threading
import time

import pytest
import requests
from helpers import FakeResponse, FakeWeb, TrickleServer, patch_http, wait_until

from core import netutil
from core.netutil import MAX_REDIRECTS, Refused, read_limited, run_parallel, safe_get

PUBLIC = "93.184.216.34"


def dns(**names):
    """A resolver for tests: name -> list of addresses (a string is one address). Unknown names fail to resolve."""
    def resolve(host):
        if host not in names:
            raise OSError(f"no such host {host}")
        value = names[host]
        return [value] if isinstance(value, str) else value
    return resolve


@pytest.fixture(autouse=True)
def _fresh_refusal_log():
    netutil._logged_refusals.clear()  # a refused (host, reason) is logged once: start every test with nothing remembered


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb()
    patch_http(monkeypatch, fake)
    return fake


# --- run_parallel --------------------------------------------------------------------------------------------------

def test_run_parallel_returns_one_result_per_item_in_order_and_a_failure_does_not_touch_the_others():
    def fn(n):
        if n == 2:
            raise ValueError("two")
        time.sleep(0.05 if n == 1 else 0)  # finish out of order
        return n * 10

    results = run_parallel(fn, [1, 2, 3], 5)
    assert [r[0] for r in results] == [True, False, True]
    assert results[0][1] == 10 and results[2][1] == 30
    assert isinstance(results[1][1], ValueError)
    assert run_parallel(fn, [], 1) == []


def test_run_parallel_marks_a_hung_item_failed_at_the_deadline_and_returns_on_time():
    gate = threading.Event()

    def fn(n):
        if n == 1:
            gate.wait(10)  # bounded, so a failing test cannot hang the suite
        return n

    try:
        start = time.monotonic()
        results = run_parallel(fn, [0, 1, 2], 0.2)
        elapsed = time.monotonic() - start
    finally:
        gate.set()
    assert elapsed < 1.0  # the deadline, not the hung item, decides
    assert results[0] == (True, 0) and results[2] == (True, 2)
    assert results[1][0] is False and isinstance(results[1][1], TimeoutError)
    assert wait_until(lambda: not [t for t in threading.enumerate() if t.name.startswith("parallel-")])


def test_run_parallel_workers_are_daemon_threads_so_a_hung_request_cannot_block_exit():
    gate, seen = threading.Event(), []

    def fn(n):
        seen.append(threading.current_thread())
        gate.wait(10)

    try:
        run_parallel(fn, [1, 2], 0.1)
        workers = [t for t in threading.enumerate() if t.name.startswith("parallel-")]
        assert len(workers) == 2 and all(t.daemon for t in workers)
    finally:
        gate.set()


# --- safe_get: what is refused -------------------------------------------------------------------------------------

REFUSED = [
    ("ftp://example.com/x", "scheme"),
    ("file:///etc/passwd", "scheme"),
    ("javascript:alert(1)", "scheme"),
    ("http:///path", "no host"),
    ("http://user:secret@example.com/", "credentials"),
    ("http://user@example.com/", "credentials"),
    ("http://127.0.0.1/", "IPv4 loopback"),
    ("http://127.1.2.3:8080/x", "IPv4 loopback, other address and port"),
    ("http://[::1]/", "IPv6 loopback"),
    ("http://[::ffff:127.0.0.1]/", "IPv4-mapped IPv6 loopback"),
    ("http://[::7f00:1]/", "IPv4-compatible IPv6 (::/96)"),
    ("http://[64:ff9b::a9fe:a9fe]/", "NAT64 for 169.254.169.254"),
    ("http://[64:ff9b:1::1]/", "local-use NAT64 (64:ff9b:1::/48)"),
    ("http://[fec0::1]/", "IPv6 site-local"),
    ("http://[fe80::1]/", "IPv6 link-local"),
    ("http://[fd00::1]/", "IPv6 unique-local"),
    ("http://10.0.0.1/", "private 10/8"),
    ("http://172.16.5.4/", "private 172.16/12"),
    ("http://192.168.1.1/", "private 192.168/16"),
    ("http://169.254.169.254/latest/meta-data/", "link-local (cloud metadata)"),
    ("http://0.0.0.0/", "unspecified"),
    ("http://100.64.0.1/", "carrier-grade NAT (not global)"),
    ("http://localname.test/", "a name that resolves to a private address"),
    ("http://two.test/", "a name with two addresses, one private"),
    ("http://v6.test/", "a name that resolves to ::1"),
    ("http://nxdomain.test/", "a name that does not resolve"),
    ("http://empty.test/", "a name that resolves to nothing"),
    ("http://[::1/", "malformed URL"),
    ("http://garbage.test/", "a resolver answer that is not an IP address"),
    ("http://example.com:99999/", "bad port"),
]
RESOLVER = dns(**{
    "localname.test": "10.1.2.3",
    "two.test": [PUBLIC, "192.168.0.9"],
    "v6.test": "::1",
    "empty.test": [],
    "garbage.test": ["not-an-ip"],
})


@pytest.mark.parametrize("url, why", REFUSED, ids=[why for _, why in REFUSED])
def test_safe_get_refuses_and_never_makes_a_request(web, url, why):
    with pytest.raises(Refused):
        safe_get(url, timeout=1, resolver=RESOLVER)
    assert web.calls == []


def test_safe_get_with_the_real_resolver_is_stopped_by_the_test_network_guard(web):
    # No resolver is injected: the default resolver runs into the autouse socket guard (tests/conftest.py),
    # which is still on. A resolver failure is a refusal, and no request is made.
    with pytest.raises(Refused):
        safe_get("http://example.com/", timeout=1)
    assert web.calls == []


def test_a_refusal_logs_a_warning_naming_the_host_and_never_the_query_or_path(web, caplog):
    with caplog.at_level(logging.WARNING, logger="core.netutil"):
        with pytest.raises(Refused):
            safe_get("http://localname.test/private/path?token=SECRET123", timeout=1, resolver=RESOLVER)
    records = [r for r in caplog.records if r.name == "core.netutil" and r.levelno == logging.WARNING]
    assert len(records) == 1
    text = records[0].getMessage()
    assert "localname.test" in text and "SECRET123" not in text and "/private/path" not in text


# --- safe_get: what is allowed, and redirects ------------------------------------------------------------------------

def test_a_public_url_is_fetched_without_following_redirects_by_requests(web):
    response = FakeResponse(200, content=b"hello")
    web.routes["https://example.com/a?b=1"] = response
    got = safe_get("https://example.com/a?b=1", timeout=1.8, headers={"User-Agent": "x"}, resolver=dns(**{"example.com": PUBLIC}))
    assert got is response and not response.closed  # the caller closes it
    ((url, kwargs),) = web.calls
    assert url == "https://example.com/a?b=1"
    assert kwargs == {"timeout": 1.8, "headers": {"User-Agent": "x"}, "stream": True, "allow_redirects": False}


def test_a_redirect_to_a_private_address_is_refused_on_the_second_hop(web):
    first = FakeResponse(302, headers={"Location": "http://internal.test/admin"})
    web.routes["https://example.com/"] = first
    web.routes["http://internal.test/admin"] = FakeResponse(200, content=b"secret")
    with pytest.raises(Refused):
        safe_get("https://example.com/", timeout=1, resolver=dns(**{"example.com": PUBLIC, "internal.test": "10.0.0.7"}))
    assert web.urls() == ["https://example.com/"]  # the second hop was never requested
    assert first.closed


@pytest.mark.parametrize("target", ["http://127.0.0.1:9/", "ftp://example.com/x", "http://user:pw@example.com/"])
def test_every_redirect_hop_gets_the_full_check_not_just_the_host_resolution(web, target):
    web.routes["https://example.com/"] = FakeResponse(301, headers={"Location": target})
    with pytest.raises(Refused):
        safe_get("https://example.com/", timeout=1, resolver=dns(**{"example.com": PUBLIC}))
    assert web.urls() == ["https://example.com/"]


def test_redirects_are_followed_up_to_the_limit_and_a_relative_location_works(web):
    resolver = dns(**{"example.com": PUBLIC})
    for hop in range(MAX_REDIRECTS):
        web.routes[f"https://example.com/{hop}"] = FakeResponse(302, headers={"Location": f"/{hop + 1}"})
    final = FakeResponse(200, content=b"done")
    web.routes[f"https://example.com/{MAX_REDIRECTS}"] = final
    assert safe_get("https://example.com/0", timeout=1, resolver=resolver) is final  # 3 redirects are fine
    assert len(web.calls) == MAX_REDIRECTS + 1

    web.calls.clear()
    web.routes[f"https://example.com/{MAX_REDIRECTS}"] = FakeResponse(302, headers={"Location": "/again"})
    with pytest.raises(Refused, match="redirect"):  # the 4th is one too many
        safe_get("https://example.com/0", timeout=1, resolver=resolver)
    assert len(web.calls) == MAX_REDIRECTS + 1


def test_a_redirect_status_without_a_location_is_returned_as_it_is(web):
    odd = FakeResponse(302)
    web.routes["https://example.com/"] = odd
    assert safe_get("https://example.com/", timeout=1, resolver=dns(**{"example.com": PUBLIC})) is odd


def test_run_parallel_with_no_time_left_starts_no_threads_at_all():
    started = []
    for deadline in (0, -1, -0.5):
        results = run_parallel(started.append, [1, 2, 3], deadline)
        assert [r[0] for r in results] == [False] * 3 and all(isinstance(r[1], TimeoutError) for r in results)
    time.sleep(0.05)
    assert started == []  # fn never ran


def test_safe_get_ignores_proxy_environment_variables(monkeypatch):
    # A proxy would make the connection differ from the address that was checked. Real sockets on loopback:
    # the origin answers, and a listening "proxy" must never be contacted.
    import http.server
    import socket

    class Origin(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    proxy = socket.socket()
    proxy.bind(("127.0.0.1", 0))
    proxy.listen(4)
    proxy.settimeout(0.3)
    threading.Thread(target=origin.serve_forever, daemon=True).start()
    monkeypatch.setattr(netutil, "_is_public", lambda address: True)  # loopback stands in for a public host
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.getsockname()[1]}")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.getsockname()[1]}")
    monkeypatch.setenv("NO_PROXY", "")
    try:
        response = safe_get(f"http://127.0.0.1:{origin.server_address[1]}/", timeout=2)
        assert response.status_code == 200 and response.content == b"ok"
        response.close()
        with pytest.raises((socket.timeout, TimeoutError)):
            proxy.accept()  # nobody connected to the proxy
    finally:
        origin.shutdown()
        origin.server_close()
        proxy.close()


def test_read_limited_stops_at_the_limit_and_at_a_wall_clock_deadline_against_a_trickling_server():
    server = TrickleServer(gap_s=0.05)
    try:
        response = requests.get(server.url, stream=True, timeout=2)
        data, timed_out = read_limited(response, 5, 5)
        assert (len(data), timed_out) == (5, False)  # the limit
        start = time.monotonic()
        data, timed_out = read_limited(response, 10**6, 0.4)
        assert timed_out is True and 0 < len(data) < 40 and time.monotonic() - start < 1.5  # the deadline, not the body
        response.close()
    finally:
        server.close()
    done = FakeResponse(200, content=b"abc")
    assert read_limited(done, 100, 5) == (b"abc", False)


# --- step 11: the session safe_get opens is closed -------------------------------------------------------------------------

@pytest.fixture
def sessions(monkeypatch):
    """Counts the sessions safe_get creates and closes (the real session is still used)."""
    made, closed = [], []
    real_session, real_close = netutil._session, requests.Session.close

    def counting_session():
        session = real_session()
        made.append(session)
        return session

    monkeypatch.setattr(netutil, "_session", counting_session)
    monkeypatch.setattr(requests.Session, "close", lambda self: (closed.append(self), real_close(self))[1])
    return made, closed


def test_one_session_serves_all_hops_and_is_closed_with_the_response_the_caller_returns_it_to(web, sessions):
    made, closed = sessions
    resolver = dns(**{"example.com": PUBLIC})
    web.routes["https://example.com/a"] = FakeResponse(302, headers={"Location": "/b"})
    final = FakeResponse(200, content=b"body")
    web.routes["https://example.com/b"] = final
    response = safe_get("https://example.com/a", timeout=1, resolver=resolver)
    assert response is final and len(made) == 1 and closed == []  # still open: the caller reads the streamed body
    response.close()
    assert closed == made and final.closed  # closed when (and only when) the response is closed


def test_the_session_is_closed_at_once_when_nothing_is_handed_back(web, sessions):
    made, closed = sessions
    resolver = dns(**{"example.com": PUBLIC, "internal.test": "10.0.0.7"})
    web.routes["https://example.com/"] = FakeResponse(302, headers={"Location": "http://internal.test/"})
    with pytest.raises(Refused):  # refused on the second hop
        safe_get("https://example.com/", timeout=1, resolver=resolver)
    assert len(made) == 1 and closed == made
    made.clear()
    closed.clear()
    for hop in range(MAX_REDIRECTS + 1):
        web.routes[f"https://example.com/r{hop}"] = FakeResponse(302, headers={"Location": f"/r{hop + 1}"})
    with pytest.raises(Refused, match="redirect"):  # too many redirects
        safe_get("https://example.com/r0", timeout=1, resolver=resolver)
    assert len(made) == 1 and closed == made
    made.clear()
    closed.clear()
    with pytest.raises(Refused):  # refused before any request
        safe_get("http://127.0.0.1/", timeout=1, resolver=resolver)
    assert len(made) == 1 and closed == made


# --- phase 2 review fix round: H6 (a refusal is logged once) and H7 (no cookies across hops) ----------------------------------------

def refusal_warnings(caplog):
    return [r for r in caplog.records if r.name == "core.netutil" and r.levelno == logging.WARNING]


def test_a_refused_host_is_logged_once_and_not_on_every_attempt(web, caplog):
    with caplog.at_level(logging.INFO, logger="core.netutil"):
        for _ in range(4):  # the same story is fetched again every minute
            with pytest.raises(Refused):
                safe_get("http://localname.test/a?x=1", timeout=1, resolver=RESOLVER)
        assert len(refusal_warnings(caplog)) == 1
        with pytest.raises(Refused):
            safe_get("http://two.test/", timeout=1, resolver=RESOLVER)  # another host: its own warning
        with pytest.raises(Refused):
            safe_get("http://localname.test/b", timeout=1, resolver=RESOLVER)  # the first again: still quiet
    assert len(refusal_warnings(caplog)) == 2


def test_the_memory_of_refused_hosts_is_bounded_so_an_old_one_is_logged_again(web, caplog):
    resolver = dns(**{f"h{n}.test": "10.0.0.9" for n in range(netutil.RECENT_REFUSALS + 2)})
    with caplog.at_level(logging.INFO, logger="core.netutil"):
        for n in range(netutil.RECENT_REFUSALS + 2):  # more distinct hosts than are remembered
            with pytest.raises(Refused):
                safe_get(f"http://h{n}.test/", timeout=1, resolver=resolver)
        assert len(netutil._logged_refusals) == netutil.RECENT_REFUSALS
        before = len(refusal_warnings(caplog))
        with pytest.raises(Refused):
            safe_get("http://h0.test/", timeout=1, resolver=resolver)  # h0 was evicted: logged again
    assert len(refusal_warnings(caplog)) == before + 1


def test_a_cookie_set_on_one_hop_is_never_sent_on_the_next(monkeypatch):
    import http.server

    seen = []

    class Hops(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/a":
                self.send_response(302)
                self.send_header("Location", "/b")
                self.send_header("Set-Cookie", "tracker=1; Path=/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                seen.append(self.headers.get("Cookie"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server_ = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hops)
    threading.Thread(target=server_.serve_forever, daemon=True).start()
    monkeypatch.setattr(netutil, "_is_public", lambda address: True)  # loopback stands in for a public host
    try:
        response = safe_get(f"http://127.0.0.1:{server_.server_address[1]}/a", timeout=2)
        assert response.status_code == 200 and response.content == b"ok"
        response.close()
    finally:
        server_.shutdown()
        server_.server_close()
    assert seen == [None]  # the second hop carried no Cookie header
