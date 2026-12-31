"""Offline security, feed-parsing, and failure-preservation tests for the refresh CLI."""
from __future__ import annotations

import http.client
import io
import socket
import ssl
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from frontier_ai_researchers.cache import CacheError, load_snapshot
from frontier_ai_researchers.feed_parser import (
    FeedParseError,
    canonicalize_item_url,
    parse_feed_metadata,
    parse_reported_date,
)
from frontier_ai_researchers.refresh import (
    FetchResponse,
    FetchSecurityError,
    FetchSizeError,
    FetchTimeoutError,
    RobotsPolicyError,
    _HostPacer,
    _PinnedHTTPSConnection,
    _RobotsCache,
    _read_bounded,
    _validate_https_url,
    fetch_pinned_https,
    resolve_and_validate_public_ip,
    resolve_and_validate_public_ips,
    run_refresh,
)
from frontier_ai_researchers.registry import load_registry

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO_ROOT / "registry" / "people.json"


@pytest.mark.parametrize(
    "bad_ip",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.10",
        "169.254.169.254",
        "100.64.0.1",
        "224.0.1.1",        # globally routable IPv4 multicast
        "239.255.255.250",  # multicast SSDP
        "240.0.0.1",        # reserved
        "::",               # unspecified IPv6
        "::1",              # loopback IPv6
        "fc00::1",          # IPv6 ULA
        "fe80::1",          # IPv6 link-local
        "fe80::1%en0",      # IPv6 scoped zone ID
        "ff02::1",          # IPv6 link-local multicast
        "ff0e::1",          # IPv6 global-scope multicast
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:224.0.1.1",
        "2002:0a00:0001::", # 6to4 transition
        "2001:0000::1",     # Teredo transition
        "64:ff9b::169.254.169.254",  # NAT64 well-known prefix
        "64:ff9b:1::10.0.0.1",       # NAT64 local-use prefix
    ],
)
def test_resolve_blocks_all_prohibited_ips(bad_ip: str):
    with pytest.raises(FetchSecurityError):
        resolve_and_validate_public_ip(bad_ip, 443)

    family = socket.AF_INET6 if ":" in bad_ip else socket.AF_INET
    fake_info = [(family, socket.SOCK_STREAM, 6, "alias.example.com", (bad_ip, 443))]
    with patch("frontier_ai_researchers.refresh.socket.getaddrinfo", return_value=fake_info):
        with pytest.raises(FetchSecurityError):
            resolve_and_validate_public_ip("feed.example.com", 443)


def test_resolve_blocks_mixed_public_and_prohibited_dns_aliases():
    fake_info = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "cdn.example.net", ("93.184.216.34", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "cdn.example.net", ("224.0.1.1", 443)),
    ]
    with patch("frontier_ai_researchers.refresh.socket.getaddrinfo", return_value=fake_info):
        with pytest.raises(FetchSecurityError):
            resolve_and_validate_public_ip("rebind.example.com", 443)


def test_non_443_and_unsafe_urls_rejected():
    creds_url = "https://" + "usr" + ":" + "pwd" + "@" + "blog.example.com/feed.xml"
    for bad_url in (
        "https://blog.example.com:8443/feed.xml",
        "https://blog.example.com:80/feed.xml",
        "https://blog.example.com:9000/feed.xml",
        "http://blog.example.com/feed.xml",
        creds_url,
        "https://localhost/feed.xml",
        "https://[fe80::1%25en0]/feed.xml",
    ):
        with pytest.raises(FetchSecurityError):
            _validate_https_url(bad_url)


def test_pinned_https_connection_uses_exact_ip_and_sni():
    fake_raw_sock = MagicMock()
    fake_tls_sock = MagicMock()
    fake_ctx = MagicMock(spec=ssl.SSLContext)
    fake_ctx.wrap_socket.return_value = fake_tls_sock

    with patch("frontier_ai_researchers.refresh.socket.create_connection", return_value=fake_raw_sock) as cc:
        conn = _PinnedHTTPSConnection(
            host="blog.example.com",
            port=443,
            pinned_ip="93.184.216.34",
            timeout=5.0,
            ssl_context=fake_ctx,
        )
        conn.connect()

    cc.assert_called_once_with(("93.184.216.34", 443), timeout=5.0)
    fake_ctx.wrap_socket.assert_called_once_with(fake_raw_sock, server_hostname="blog.example.com")
    assert conn.sock is fake_tls_sock


def test_pinned_https_connection_falls_back_across_validated_ips():
    fake_infos = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "dual.example.com", ("2606:2800:220:1:248:1893:25c8:1946", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "dual.example.com", ("93.184.216.34", 443)),
    ]
    with patch("frontier_ai_researchers.refresh.socket.getaddrinfo", return_value=fake_infos) as gai:
        ips = resolve_and_validate_public_ips("dual.example.com", 443)
    assert gai.call_count == 1
    assert ips == ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"]

    fake_raw_sock = MagicMock()
    fake_tls_sock = MagicMock()
    fake_ctx = MagicMock(spec=ssl.SSLContext)
    fake_ctx.wrap_socket.return_value = fake_tls_sock

    attempts = []

    def fake_create(addr, timeout=None):
        attempts.append(addr)
        if len(attempts) == 1:
            raise OSError(51, "Network is unreachable")
        return fake_raw_sock

    with patch("frontier_ai_researchers.refresh.socket.create_connection", side_effect=fake_create):
        conn = _PinnedHTTPSConnection(
            host="dual.example.com",
            port=443,
            pinned_ip=ips,
            timeout=5.0,
            ssl_context=fake_ctx,
        )
        conn.connect()

    assert attempts == [
        ("2606:2800:220:1:248:1893:25c8:1946", 443),
        ("93.184.216.34", 443),
    ]
    fake_ctx.wrap_socket.assert_called_once_with(fake_raw_sock, server_hostname="dual.example.com")
    assert conn.sock is fake_tls_sock


def test_pinned_connection_preserves_host_sni_identity_encoding_and_re_pins_redirects():
    calls: list[tuple[str, int, str]] = []
    dns_hosts: list[str] = []
    hop_guards: list[str] = []
    seen_headers: list[dict[str, str]] = []
    responses = [
        (302, [("Location", "https://cdn.example.net/final.xml")]),
        (200, [("Content-Type", "application/xml")]),
    ]

    def fake_getaddrinfo(host, port, type=0, flags=0):
        dns_hosts.append(host)
        ip = "93.184.216.34" if host == "blog.example.com" else "93.184.216.35"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, host, (ip, port))]

    class FakeResp:
        def __init__(self, status, headers, body=b""):
            self.status = status
            self._headers = headers
            self._buf = io.BytesIO(body)

        def getheaders(self):
            return self._headers

        def read1(self, n=-1):
            return self._buf.read1(n)

    class FakePinnedConn:
        def __init__(self, host, port, pinned_ip, timeout, ssl_context):
            assert ssl_context.check_hostname is True
            assert ssl_context.verify_mode == ssl.CERT_REQUIRED
            calls.append((host, port, pinned_ip))
            self._idx = len(calls) - 1
            self.sock = None

        def request(self, method, path, headers=None):
            assert method == "GET"
            assert headers["Accept-Encoding"] == "identity"
            seen_headers.append(dict(headers))

        def getresponse(self):
            status, hdrs = responses[self._idx]
            return FakeResp(status, hdrs, b"<rss/>" if status == 200 else b"")

        def close(self):
            pass

    with (
        patch("frontier_ai_researchers.refresh.socket.getaddrinfo", side_effect=fake_getaddrinfo),
        patch("frontier_ai_researchers.refresh._PinnedHTTPSConnection", FakePinnedConn),
    ):
        resp = fetch_pinned_https(
            "https://blog.example.com/feed.xml",
            etag='"v1"',
            hop_guard=lambda u: hop_guards.append(u),
        )

    assert resp.status == 200
    assert resp.final_url == "https://cdn.example.net/final.xml"
    assert seen_headers[0]["If-None-Match"] == '"v1"'
    assert "If-None-Match" not in seen_headers[1]
    assert dns_hosts == ["blog.example.com", "cdn.example.net"]
    assert hop_guards == [
        "https://blog.example.com/feed.xml",
        "https://cdn.example.net/final.xml",
    ]
    assert calls == [
        ("blog.example.com", 443, "93.184.216.34"),
        ("cdn.example.net", 443, "93.184.216.35"),
    ]


@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://insecure.example.com/feed.xml",
        "https://cdn.example.net:8443/feed.xml",
    ],
)
def test_redirect_to_http_or_non_443_rejected(redirect_target: str):
    fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    class FakeResp:
        def __init__(self, location):
            self.status = 302
            self._loc = location

        def getheaders(self):
            return [("Location", self._loc)]

    class RedirectConn:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return FakeResp(redirect_target)

        def close(self):
            pass

    with (
        patch("frontier_ai_researchers.refresh.socket.getaddrinfo", return_value=fake_dns),
        patch("frontier_ai_researchers.refresh._PinnedHTTPSConnection", RedirectConn),
    ):
        with pytest.raises(FetchSecurityError):
            fetch_pinned_https("https://blog.example.com/feed.xml")


def test_redirect_to_disallowed_same_origin_path_and_cross_origin_robots_checked():
    fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    requested_urls: list[str] = []

    class FakeResp:
        def __init__(self, status, headers, body=b""):
            self.status = status
            self._headers = headers
            self._buf = io.BytesIO(body)

        def getheaders(self):
            return self._headers

        def read1(self, n=-1):
            return self._buf.read1(n)

    class SameOriginConn:
        def __init__(self, host, port, pinned_ip, timeout, ssl_context):
            self._host = host
            self.sock = None

        def request(self, method, path, headers=None):
            requested_urls.append(f"https://{self._host}{path}")

        def getresponse(self):
            return FakeResp(302, [("Location", "https://blog.example.com/private/feed.xml")])

        def close(self):
            pass

    def robots_fetcher(url, max_bytes=0, hop_guard=None):
        if url == "https://blog.example.com/robots.txt":
            return FetchResponse(
                status=200,
                headers={"content-type": "text/plain"},
                body=b"User-agent: *\nDisallow: /private/\n",
                final_url=url,
            )
        return FetchResponse(
            status=200,
            headers={"content-type": "text/plain"},
            body=b"User-agent: *\nDisallow: /\n",
            final_url=url,
        )

    robots = _RobotsCache(pacer=_HostPacer(min_spacing=0.0), fetcher=robots_fetcher)

    def guard(u: str):
        ok, reason = robots.check_allowed(u)
        if not ok:
            raise RobotsPolicyError(reason, reason)

    with (
        patch("frontier_ai_researchers.refresh.socket.getaddrinfo", return_value=fake_dns),
        patch("frontier_ai_researchers.refresh._PinnedHTTPSConnection", SameOriginConn),
    ):
        with pytest.raises(RobotsPolicyError) as exc:
            fetch_pinned_https("https://blog.example.com/public.xml", hop_guard=guard)
    assert exc.value.code == "robots_disallowed"
    assert requested_urls == ["https://blog.example.com/public.xml"]

    cross_requested: list[str] = []

    class CrossOriginConn:
        def __init__(self, host, port, pinned_ip, timeout, ssl_context):
            self._host = host
            self.sock = None

        def request(self, method, path, headers=None):
            cross_requested.append(f"https://{self._host}{path}")

        def getresponse(self):
            return FakeResp(302, [("Location", "https://other.example.net/feed.xml")])

        def close(self):
            pass

    with (
        patch("frontier_ai_researchers.refresh.socket.getaddrinfo", return_value=fake_dns),
        patch("frontier_ai_researchers.refresh._PinnedHTTPSConnection", CrossOriginConn),
    ):
        with pytest.raises(RobotsPolicyError) as exc:
            fetch_pinned_https("https://blog.example.com/public.xml", hop_guard=guard)
    assert exc.value.code == "robots_disallowed"
    assert cross_requested == ["https://blog.example.com/public.xml"]


def test_body_size_and_real_socket_slow_trickle_deadline():
    class BigResp:
        def __init__(self):
            self._buf = io.BytesIO(b"x" * 100)

        def read1(self, n=-1):
            return self._buf.read1(n)

    with pytest.raises(FetchSizeError):
        _read_bounded(BigResp(), max_bytes=50)

    # Real socketpair + http.client.HTTPResponse trickling 1 byte every 30ms.
    server_sock, client_sock = socket.socketpair()
    stop = threading.Event()

    def _trickle() -> None:
        try:
            server_sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\nConnection: close\r\n\r\n")
            for _ in range(20):
                if stop.is_set():
                    break
                server_sock.sendall(b"a")
                time.sleep(0.03)
        except OSError:
            pass
        finally:
            server_sock.close()

    t = threading.Thread(target=_trickle, daemon=True)
    t.start()
    try:
        resp = http.client.HTTPResponse(client_sock)
        resp.begin()
        with pytest.raises(FetchTimeoutError):
            _read_bounded(
                resp,
                max_bytes=1024,
                deadline=time.monotonic() + 0.08,
                per_op_timeout=1.0,
            )
    finally:
        stop.set()
        client_sock.close()
        t.join(timeout=1.0)


@pytest.mark.parametrize(
    "raw_http,expected_body",
    [
        # Exact EBADF regression: Content-Length > 0 with Connection: close!
        (b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\nhello world", b"hello world"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n", b""),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n",
            b"hello world",
        ),
        (b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\neof body", b"eof body"),
    ],
)
def test_read_bounded_completes_cleanly_after_connection_close(raw_http: bytes, expected_body: bytes):
    server_sock, client_sock = socket.socketpair()

    def _send() -> None:
        try:
            server_sock.sendall(raw_http)
        finally:
            server_sock.close()

    t = threading.Thread(target=_send, daemon=True)
    t.start()
    try:
        resp = http.client.HTTPResponse(client_sock)
        resp.begin()
        # Simulate HTTPSConnection.getresponse() closing its handle on Connection: close.
        client_sock.close()
        body = _read_bounded(
            resp,
            max_bytes=1024,
            deadline=time.monotonic() + 5.0,
            per_op_timeout=2.0,
        )
        assert body == expected_body
    finally:
        resp.close()
        t.join(timeout=1.0)


def test_robots_404_skips_oversized_body():
    server_sock, client_sock = socket.socketpair()
    payload = (
        b"HTTP/1.1 404 Not Found\r\n"
        b"Content-Type: text/html\r\n"
        b"Content-Length: 400000\r\n"
        b"Connection: close\r\n\r\n"
        + b"x" * 100
    )

    def _send() -> None:
        try:
            server_sock.sendall(payload)
        finally:
            server_sock.close()

    t = threading.Thread(target=_send, daemon=True)
    t.start()
    try:
        resp = http.client.HTTPResponse(client_sock)
        resp.begin()
        fake_conn = MagicMock()
        fake_conn.getresponse.return_value = resp
        fake_conn.sock = client_sock
        fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            patch("frontier_ai_researchers.refresh.socket.getaddrinfo", return_value=fake_dns),
            patch("frontier_ai_researchers.refresh._PinnedHTTPSConnection", return_value=fake_conn),
        ):
            robots = _RobotsCache(pacer=_HostPacer(min_spacing=0.0))
            allowed, reason = robots.check_allowed("https://example.org/feed.xml")
        assert (allowed, reason) == (True, "ok")
    finally:
        resp.close()
        client_sock.close()
        t.join(timeout=1.0)


@pytest.mark.parametrize(
    "status,headers,body,expected_allowed,expected_reason",
    [
        (404, {}, b"", True, "ok"),
        (410, {}, b"", True, "ok"),
        (401, {}, b"", False, "access_denied"),
        (403, {}, b"", False, "access_denied"),
        (429, {}, b"", False, "access_denied"),
        (500, {}, b"", False, "robots_unavailable"),
        (503, {}, b"", False, "robots_unavailable"),
        (400, {}, b"", False, "robots_unavailable"),
        (200, {"content-type": "text/plain"}, b"User-agent: *\x00Disallow: /", False, "robots_unavailable"),
        (200, {"content-type": "text/plain"}, b"\xff\xfeinvalid-utf8", False, "robots_unavailable"),
        (200, {"content-type": "text/html"}, b"<html><body>Challenge</body></html>", False, "robots_unavailable"),
        (200, {"content-type": "text/plain"}, b"<!DOCTYPE html><html>Just a moment...</html>", False, "robots_unavailable"),
        # UTF-8 BOM on line 1 MUST still parse Disallow: / (never fail open!)
        (200, {"content-type": "text/plain"}, b"\xef\xbb\xbfUser-agent: *\nDisallow: /\n", False, "robots_disallowed"),
        # Excessive Crawl-delay fails closed
        (200, {"content-type": "text/plain"}, b"User-agent: *\nCrawl-delay: 60\n", False, "robots_crawl_delay_exceeded"),
    ],
)
def test_robots_fail_closed_semantics(
    status: int, headers: dict[str, str], body: bytes, expected_allowed: bool, expected_reason: str
):
    def fake_fetcher(url, max_bytes=0, hop_guard=None):
        return FetchResponse(status=status, headers=headers, body=body, final_url=url)

    robots = _RobotsCache(pacer=_HostPacer(min_spacing=0.0), fetcher=fake_fetcher)
    allowed, reason = robots.check_allowed("https://example.org/feed.xml")
    assert (allowed, reason) == (expected_allowed, expected_reason)


@pytest.mark.parametrize(
    "unsafe_xml",
    [
        b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "https://dtd-sentinel.example/external.ent">]><rss>&xxe;</rss>',
        b'<?xml version="1.0"?><!doctype html><html></html>',
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><rss/>'.encode("utf-16"),
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><rss/>'.encode("utf-32-le"),
    ],
)
def test_xxe_and_dtd_rejected(unsafe_xml: bytes):
    with pytest.raises(FeedParseError):
        parse_feed_metadata(unsafe_xml, base_url="https://blog.example.com/feed.xml")


def test_feed_parser_url_safety_script_suppression_and_naive_dates():
    assert canonicalize_item_url("https://blog.example.com:8443/p", "https://blog.example.com/") is None
    assert canonicalize_item_url("https://blog.example.com:abc/p", "https://blog.example.com/") is None
    assert canonicalize_item_url("https://10.0.0.1/p", "https://blog.example.com/") is None
    assert canonicalize_item_url("https://169.254.169.254/latest", "https://blog.example.com/") is None
    assert canonicalize_item_url("https://blog.example.com/p?token=abc", "https://blog.example.com/") is None
    assert canonicalize_item_url("https://blog.example.com/p\x00bad", "https://blog.example.com/") is None
    assert canonicalize_item_url("https://blog.example.com/" + "a" * 2100, "https://blog.example.com/") is None

    # Naive date+time without timezone MUST NOT invent UTC.
    assert parse_reported_date("2026-12-20T16:30:00") == (None, "unknown")
    assert parse_reported_date("Sun, 20 Dec 2026 16:30:00") == (None, "unknown")
    assert parse_reported_date("2026-12-20") == ("2026-12-20", "date_only")
    assert parse_reported_date("2026-12-20T16:30:00Z") == ("2026-12-20T16:30:00Z", "exact")

    rss = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Test</title>
      <item>
        <title>&lt;script&gt;alert(1)&lt;/script&gt;&lt;b&gt;Clean Title&lt;/b&gt;</title>
        <link>https://blog.example.com/posts/1?utm_source=rss#top</link>
        <pubDate>Sun, 20 Dec 2026 16:30:00 GMT</pubDate>
        <description>&lt;p&gt;Body discarded&lt;/p&gt;</description>
      </item>
      <item>
        <title>Bad Link Ignored Without Crashing Feed</title>
        <link>https://10.0.0.1/internal</link>
      </item>
      <item>
        <title>Undated Post</title>
        <link>/posts/2</link>
      </item>
    </channel></rss>"""
    items = parse_feed_metadata(rss, base_url="https://blog.example.com/feed.xml")
    assert len(items) == 2
    assert items[0]["title"] == "Clean Title"
    assert items[0]["canonical_url"] == "https://blog.example.com/posts/1"
    assert items[1]["canonical_url"] == "https://blog.example.com/posts/2"
    assert items[1]["published_at"] is None

    # UTF-8 BOM feed + <!DOCTYPE html> inside CDATA/description MUST succeed (no false positive)!
    bom_cdata_rss = (
        b"\xef\xbb\xbf<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
        b"<rss version=\"2.0\"><channel><title>BOM Test</title>"
        b"<item>"
        b"<title>Unclosed &lt;p tag sanitized</title>"
        b"<link>https://blog.example.com/posts/bom</link>"
        b"<description><![CDATA[Example snippet: <!DOCTYPE html><html></html>]]></description>"
        b"</item></channel></rss>"
    )
    bom_items = parse_feed_metadata(bom_cdata_rss, base_url="https://blog.example.com/feed.xml")
    assert len(bom_items) == 1
    assert "<p" not in bom_items[0]["title"].lower()
    assert bom_items[0]["canonical_url"] == "https://blog.example.com/posts/bom"


def test_mixed_refresh_back_to_back_ids_corrupt_cache_fail_closed_and_noop(tmp_path: Path):
    reg = load_registry(REGISTRY_PATH)
    feeds = [p for p in reg.people if p.source_status == "verified_feed"]
    p1, p2 = feeds[0], feeds[1]
    no_feed = next(p for p in reg.people if p.source_status == "blog_no_feed")

    # Selecting only a no_feed person MUST NOT write a fake fresh snapshot.
    noop = run_refresh(reg, tmp_path, person_ids=[no_feed.person_id])
    assert noop["snapshot_written"] is False
    assert not (tmp_path / "current.json").exists()

    rss_p1 = b"""<rss version="2.0"><channel>
      <item><title>P1 Post</title><link>https://example.org/p1</link><pubDate>Mon, 21 Dec 2026 00:00:00 GMT</pubDate></item>
    </channel></rss>"""
    rss_p2 = b"""<rss version="2.0"><channel>
      <item><title>P2 Cached</title><link>https://example.org/p2</link><pubDate>Tue, 22 Dec 2026 00:00:00 GMT</pubDate></item>
    </channel></rss>"""

    def seed_fetcher(url, etag=None, last_modified=None, max_bytes=0, hop_guard=None):
        if url.endswith("/robots.txt"):
            return FetchResponse(status=404, headers={}, body=b"", final_url=url)
        body = rss_p1 if url == p1.rss_url else rss_p2
        return FetchResponse(status=200, headers={"etag": '"seed"'}, body=body, final_url=url)

    m1 = run_refresh(reg, tmp_path, person_ids=[p1.person_id, p2.person_id], fetcher=seed_fetcher)
    assert m1["attempted_statuses"] == {"healthy": 2}
    assert m1["skipped_non_https_feeds"] == 1

    def mixed_fetcher(url, etag=None, last_modified=None, max_bytes=0, hop_guard=None):
        if url.endswith("/robots.txt"):
            return FetchResponse(status=404, headers={}, body=b"", final_url=url)
        if url == p1.rss_url:
            assert etag == '"seed"'
            return FetchResponse(status=304, headers={}, body=b"", final_url=url)
        return FetchResponse(status=403, headers={}, body=b"denied", final_url=url)

    m2 = run_refresh(reg, tmp_path, person_ids=[p1.person_id, p2.person_id], fetcher=mixed_fetcher)
    assert m2["snapshot_id"] != m1["snapshot_id"]
    assert m2["attempted_statuses"] == {"access_denied": 1, "not_modified": 1}
    snap = load_snapshot(tmp_path, reg)
    assert len(snap.items) == 2
    assert snap.health_by_source[p1.source_id]["status"] == "not_modified"
    assert snap.health_by_source[p2.source_id]["status"] == "access_denied"

    # Corrupt active cache MUST cause run_refresh to fail closed (not wipe history).
    (tmp_path / "snapshots" / m2["snapshot_id"] / "latest_updates.json").write_text("corrupt", encoding="utf-8")
    with pytest.raises(CacheError):
        run_refresh(reg, tmp_path, person_ids=[p1.person_id], fetcher=seed_fetcher)

    # Fresh cache: verify safe count-only stale_reasons & error_classes + oversized header drop.
    diag_dir = tmp_path / "diag_cache"

    def err_fetcher(url, etag=None, last_modified=None, max_bytes=0, hop_guard=None):
        if url.endswith("/robots.txt"):
            raise OSError(9, "Bad file descriptor")
        if hop_guard is not None:
            cm = hop_guard(url)
            if cm is not None:
                with cm:
                    raise AssertionError("Should not reach feed fetch")
        raise AssertionError("Should not reach feed fetch")

    m_err = run_refresh(reg, diag_dir, person_ids=[p1.person_id], fetcher=err_fetcher)
    assert m_err["attempted_statuses"] == {"failed": 1}
    assert m_err["attempted_stale_reasons"] == {"robots_unavailable": 1}
    assert m_err["attempted_error_classes"] == {"robots:OSError(errno=9)": 1}

    hdr_dir = tmp_path / "hdr_cache"

    def big_hdr_fetcher(url, etag=None, last_modified=None, max_bytes=0, hop_guard=None):
        if url.endswith("/robots.txt"):
            return FetchResponse(status=404, headers={}, body=b"", final_url=url)
        return FetchResponse(
            status=200,
            headers={"etag": '"' + "e" * 300 + '"', "last-modified": "x" * 300},
            body=rss_p1,
            final_url=url,
        )

    run_refresh(reg, hdr_dir, person_ids=[p1.person_id], fetcher=big_hdr_fetcher)
    hdr_snap = load_snapshot(hdr_dir, reg)
    assert hdr_snap.health_by_source[p1.source_id]["etag"] is None
    assert hdr_snap.health_by_source[p1.source_id]["last_modified"] is None
