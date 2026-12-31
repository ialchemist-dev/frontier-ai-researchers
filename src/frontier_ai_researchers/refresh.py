"""Separate, explicit, bounded local refresh CLI for registered HTTPS RSS/Atom feeds.

Security controls:
- Accepts ONLY pre-verified https:// (port 443) rss_url values from registry/people.json.
- Resolves DNS once per hop (AI_CANONNAME) and rejects ANY prohibited IP across all
  returned addresses: non-global, multicast (IPv4/IPv6), reserved, loopback, link-local,
  private, unspecified, site-local, scoped IPv6 zone IDs, mapped/6to4/Teredo IPv6, and NAT64
  prefixes (64:ff9b::/96, 64:ff9b:1::/48).
- Connects directly to validated public IPs (trying all validated IPs in order with zero
  second DNS lookup) while preserving original hostname for TLS SNI, cert verification, and
  HTTP Host header (no DNS rebinding).
- Manual redirect loop (<= 3 hops, https:// port 443 only) with per-hop robots.txt check,
  per-hop host pacing/serialization (max 1 concurrent request per host), and fresh DNS
  validation/IP pinning on every hop. Fails closed; never retries without hop_guard.
- Streaming body cap (2 MB feeds, 256 KB robots.txt) with identity encoding.
- Timeout note (honest scope): DNS (`getaddrinfo`) and TLS/header reads are bounded by the
  10s per-operation socket timeout (not a hard cross-thread OS deadline); response body reads
  enforce the 20s monotonic wall-clock deadline via `read1()` + live socket timeout clamping.
- Fail-closed robots.txt: only 404/410 allow when absent (body skipped); 401/403/429 deny/defer;
  HTML/challenge/non-plain-text 200 responses, UTF-8/NUL errors, and excessive Crawl-delay
  fail closed; UTF-8 BOM handled via `utf-8-sig`.
- Fails closed on corrupt cache (`CacheError`) instead of wiping previous history.
- Uses immutable microsecond+nonce snapshot IDs and preserves prior items on per-source failure.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import http.client
import ipaddress
import re
import socket
import ssl
import sys
import threading
import time
import urllib.robotparser
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence
from urllib.parse import urljoin, urlsplit

from . import __version__
from .cache import CacheError, default_cache_dir, load_snapshot, write_snapshot_atomic
from .feed_parser import MAX_ITEMS_PER_SOURCE, FeedParseError, parse_feed_metadata
from .query import parse_utc
from .registry import PersonRecord, Registry, load_registry, make_item_id

USER_AGENT = (
    f"frontier-ai-researchers-refresh/{__version__} "
    "(+https://github.com/ialchemist-dev/frontier-ai-researchers; local metadata-only RSS refresh)"
)
MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_ROBOTS_BYTES = 256 * 1024
MAX_HEADER_LEN = 256
CONNECT_READ_TIMEOUT_SEC = 10.0
MAX_TOTAL_READ_SEC = 20.0
ALLOWED_HTTPS_PORT = 443
MAX_REDIRECTS = 3
MAX_WORKERS = 4
MIN_HOST_SPACING_SEC = 1.5
MAX_CRAWL_DELAY_SEC = 10.0
CONSECUTIVE_FAIL_STALE_THRESHOLD = 3
DEFAULT_FEED_ACCEPT = (
    "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.1"
)
ROBOTS_ACCEPT = "text/plain, */*;q=0.1"
ROBOTS_NO_BODY_STATUSES = frozenset({401, 403, 404, 410, 429})

_NAT64_NETS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)
_HTML_CHALLENGE_RE = re.compile(
    r"(?:<!\s*doctype\s+html|<\s*(?:html|head|body|script|title)\b|cf-browser-verification|just a moment\.\.\.)",
    re.IGNORECASE,
)


class FetchSecurityError(Exception):
    """Raised when a URL, port, redirect, or resolved IP violates SSRF/TLS rules."""


class FetchSizeError(Exception):
    """Raised when a response body exceeds the configured byte limit."""


class FetchTimeoutError(Exception):
    """Raised when response body reading exceeds the monotonic wall-clock deadline."""


class RobotsPolicyError(Exception):
    """Raised when robots.txt disallows or cannot be safely verified for a hop."""

    def __init__(self, code: str, message: str, error_class: str | None = None) -> None:
        self.code = code
        self.message = message
        self.error_class = error_class
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class FetchResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    final_url: str


def _normalize_error_class(exc: BaseException) -> str:
    """Return a safe count-only error class token with zero raw messages, URLs, or IPs."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "SSLCertVerificationError"
    if isinstance(exc, ssl.SSLError):
        return f"SSLError({type(exc).__name__})"
    if isinstance(exc, OSError) and exc.errno is not None:
        return f"{type(exc).__name__}(errno={exc.errno})"
    return type(exc).__name__


def _safe_header_val(val: str | None) -> str | None:
    if isinstance(val, str) and len(val) <= MAX_HEADER_LEN:
        return val
    return None


def _is_prohibited_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        not addr.is_global
        or addr.is_multicast
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_unspecified
        or bool(getattr(addr, "is_site_local", False))
    )


def _validate_single_ip(raw_ip: str) -> str:
    if "%" in raw_ip:
        raise FetchSecurityError("Scoped IPv6 address with zone ID is forbidden.")
    addr = ipaddress.ip_address(raw_ip)
    if addr.version == 6:
        if getattr(addr, "scope_id", None):
            raise FetchSecurityError("Scoped IPv6 address is forbidden.")
        if (
            addr.ipv4_mapped is not None
            or addr.sixtofour is not None
            or addr.teredo is not None
            or any(addr in net for net in _NAT64_NETS)
        ):
            raise FetchSecurityError("Mapped, transition, or NAT64 IPv6 address is forbidden.")
    if _is_prohibited_ip(addr):
        raise FetchSecurityError(f"Blocked prohibited IP address: {raw_ip}")
    return str(addr)


def _validate_https_url(url: str) -> tuple[str, int, str]:
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise FetchSecurityError(f"Only https:// URLs are allowed (got {parts.scheme!r}).")
    if not parts.hostname:
        raise FetchSecurityError("URL is missing a hostname.")
    if parts.username or parts.password:
        raise FetchSecurityError("URLs containing credentials are forbidden.")
    try:
        port = parts.port
    except ValueError as exc:
        raise FetchSecurityError("URL contains an invalid port.") from exc
    if port is not None and port != ALLOWED_HTTPS_PORT:
        raise FetchSecurityError(f"Only HTTPS port {ALLOWED_HTTPS_PORT} is allowed (got {port}).")
    host = parts.hostname.lower()
    if "%" in host or host == "localhost" or "." not in host:
        raise FetchSecurityError(f"Disallowed hostname: {host!r}.")
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return host, ALLOWED_HTTPS_PORT, path


def resolve_and_validate_public_ips(host: str, port: int = ALLOWED_HTTPS_PORT) -> list[str]:
    """Resolve DNS once and reject the host if ANY resolved address is prohibited.

    Returns all deduplicated validated public IPs in resolver order.
    """
    if port != ALLOWED_HTTPS_PORT:
        raise FetchSecurityError(f"Only HTTPS port {ALLOWED_HTTPS_PORT} is allowed (got {port}).")
    if "%" in host:
        raise FetchSecurityError("Scoped IPv6 host literal is forbidden.")

    is_literal = False
    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        return [_validate_single_ip(host)]

    infos = socket.getaddrinfo(
        host,
        port,
        type=socket.SOCK_STREAM,
        flags=socket.AI_CANONNAME,
    )
    if not infos:
        raise FetchSecurityError(f"DNS returned no addresses for {host}")

    validated: list[str] = []
    seen: set[str] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = _validate_single_ip(str(sockaddr[0]))
        if ip_str not in seen:
            seen.add(ip_str)
            validated.append(ip_str)

    return validated


def resolve_and_validate_public_ip(host: str, port: int = ALLOWED_HTTPS_PORT) -> str:
    """Return the first validated public IP (rejects host if ANY address is prohibited)."""
    return resolve_and_validate_public_ips(host, port)[0]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting only to pre-validated IPs while preserving SNI & Host."""

    def __init__(
        self,
        host: str,
        port: int,
        pinned_ip: str | Sequence[str],
        timeout: float = CONNECT_READ_TIMEOUT_SEC,
        ssl_context: ssl.SSLContext | None = None,
        deadline: float | None = None,
    ) -> None:
        super().__init__(host=host, port=port, timeout=timeout, context=ssl_context)
        self._pinned_ips: tuple[str, ...] = (
            (pinned_ip,) if isinstance(pinned_ip, str) else tuple(pinned_ip)
        )
        self._deadline = deadline

    def connect(self) -> None:
        last_exc: Exception | None = None
        for ip in self._pinned_ips:
            per_attempt_timeout = _remaining_timeout(self._deadline, float(self.timeout or CONNECT_READ_TIMEOUT_SEC))
            try:
                raw_sock = socket.create_connection((ip, self.port), timeout=per_attempt_timeout)
            except OSError as exc:
                last_exc = exc
                continue
            try:
                tls_sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
            except Exception:
                raw_sock.close()
                raise
            self.sock = tls_sock
            return
        if last_exc is not None:
            raise last_exc
        raise FetchSecurityError("No validated public IPs available for connection.")


def _extract_live_socket(resp: Any, fallback_sock: Any = None) -> Any:
    """Return underlying socket only if still open."""
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        return sock
    return fallback_sock


def _is_resp_closed(resp: Any) -> bool:
    isclosed = getattr(resp, "isclosed", None)
    return bool(isclosed()) if callable(isclosed) else False


def _remaining_timeout(deadline: float | None, per_op_timeout: float) -> float:
    if deadline is None:
        return per_op_timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchTimeoutError("Request exceeded total wall-clock deadline.")
    return min(remaining, per_op_timeout)


def _read_bounded(
    resp: Any,
    max_bytes: int,
    *,
    deadline: float | None = None,
    sock: Any = None,
    per_op_timeout: float = CONNECT_READ_TIMEOUT_SEC,
) -> bytes:
    """Read response body using `read1()` without touching closed sockets after EOF/Length=0."""
    chunks: list[bytes] = []
    total = 0
    read_fn = getattr(resp, "read1", None) or resp.read

    while True:
        if _is_resp_closed(resp):
            break
        if deadline is not None:
            remaining = _remaining_timeout(deadline, per_op_timeout)
            live_sock = _extract_live_socket(resp, fallback_sock=sock)
            if live_sock is not None and hasattr(live_sock, "settimeout"):
                fileno_fn = getattr(live_sock, "fileno", None)
                if not callable(fileno_fn) or fileno_fn() != -1:
                    live_sock.settimeout(remaining)
        try:
            chunk = read_fn(16384)
        except (TimeoutError, socket.timeout) as exc:
            if deadline is not None and time.monotonic() >= deadline:
                raise FetchTimeoutError("Request exceeded total wall-clock deadline.") from exc
            raise
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise FetchSizeError(f"Response body exceeded limit of {max_bytes} bytes.")
        chunks.append(chunk)
        if _is_resp_closed(resp):
            break
        if deadline is not None and time.monotonic() >= deadline:
            raise FetchTimeoutError("Request exceeded total wall-clock deadline.")
    return b"".join(chunks)


def fetch_pinned_https(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    max_bytes: int = MAX_FEED_BYTES,
    timeout: float = CONNECT_READ_TIMEOUT_SEC,
    total_timeout: float = MAX_TOTAL_READ_SEC,
    max_redirects: int = MAX_REDIRECTS,
    user_agent: str = USER_AGENT,
    accept: str = DEFAULT_FEED_ACCEPT,
    skip_body_statuses: frozenset[int] = frozenset(),
    hop_guard: Callable[[str], contextlib.AbstractContextManager[None] | None] | None = None,
) -> FetchResponse:
    """Fetch an HTTPS (port 443) URL with pinned IPs, per-hop guard, and body deadline."""
    current_url = url
    deadline = time.monotonic() + total_timeout
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = True
    ssl_ctx.verify_mode = ssl.CERT_REQUIRED

    for hop in range(max_redirects + 1):
        host, port, path = _validate_https_url(current_url)
        guard_cm = hop_guard(current_url) if hop_guard is not None else None
        cm = guard_cm if guard_cm is not None else contextlib.nullcontext()
        with cm:
            hop_timeout = _remaining_timeout(deadline, timeout)
            pinned_ips = resolve_and_validate_public_ips(host, port)
            pinned_arg: str | Sequence[str] = pinned_ips[0] if len(pinned_ips) == 1 else pinned_ips

            headers = {
                "User-Agent": user_agent,
                "Accept": accept,
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
            if hop == 0:
                if etag:
                    headers["If-None-Match"] = etag
                if last_modified:
                    headers["If-Modified-Since"] = last_modified

            conn = _PinnedHTTPSConnection(
                host=host,
                port=port,
                pinned_ip=pinned_arg,
                timeout=hop_timeout,
                ssl_context=ssl_ctx,
            )
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                status = resp.status

                if status in (301, 302, 303, 307, 308):
                    location = resp_headers.get("location")
                    if not location:
                        raise FetchSecurityError(f"Redirect HTTP {status} missing Location header.")
                    if hop >= max_redirects:
                        raise FetchSecurityError(f"Exceeded maximum redirect limit ({max_redirects}).")
                    next_url = urljoin(current_url, location)
                    _validate_https_url(next_url)
                    current_url = next_url
                    continue

                if status == 304 or status in skip_body_statuses:
                    return FetchResponse(status=status, headers=resp_headers, body=b"", final_url=current_url)

                cl = resp_headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise FetchSizeError(f"Content-Length {cl} exceeds limit of {max_bytes} bytes.")

                body = _read_bounded(
                    resp,
                    max_bytes,
                    deadline=deadline,
                    sock=getattr(conn, "sock", None),
                    per_op_timeout=timeout,
                )
                return FetchResponse(status=status, headers=resp_headers, body=body, final_url=current_url)
            finally:
                conn.close()

    raise FetchSecurityError(f"Exceeded maximum redirect limit ({max_redirects}).")


class _HostPacer:
    """Serialize in-flight requests per host (max 1 concurrent) with minimum spacing."""

    def __init__(self, min_spacing: float = MIN_HOST_SPACING_SEC) -> None:
        self._min_spacing = min_spacing
        self._meta_lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._last_by_host: dict[str, float] = {}
        self._delay_by_host: dict[str, float] = {}

    def _get_lock(self, host: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._host_locks.get(host)
            if lock is None:
                lock = threading.Lock()
                self._host_locks[host] = lock
            return lock

    def set_crawl_delay(self, host: str, delay_sec: float) -> None:
        with self._meta_lock:
            prev = self._delay_by_host.get(host, self._min_spacing)
            self._delay_by_host[host] = max(prev, delay_sec)

    @contextlib.contextmanager
    def acquire(self, host: str) -> Iterator[None]:
        host_lock = self._get_lock(host)
        with host_lock:
            with self._meta_lock:
                spacing = self._delay_by_host.get(host, self._min_spacing)
                prev = self._last_by_host.get(host)
            now = time.monotonic()
            if prev is not None and (now - prev) < spacing:
                time.sleep(spacing - (now - prev))
            try:
                yield
            finally:
                with self._meta_lock:
                    self._last_by_host[host] = time.monotonic()

    def wait(self, host: str) -> None:
        with self.acquire(host):
            pass


def _is_plain_text_robots_response(resp: FetchResponse) -> bool:
    ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype and ctype != "text/plain":
        return False
    if b"\x00" in resp.body:
        return False
    return True


class _RobotsCache:
    """Fail-closed, single-flight per-origin robots.txt cache with safe error classes."""

    def __init__(self, pacer: _HostPacer, fetcher=fetch_pinned_https) -> None:
        self._pacer = pacer
        self._fetcher = fetcher
        self._meta_lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._cache: dict[str, tuple[str, urllib.robotparser.RobotFileParser | None, str | None]] = {}

    def _get_host_lock(self, host: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._host_locks.get(host)
            if lock is None:
                lock = threading.Lock()
                self._host_locks[host] = lock
            return lock

    def check_allowed_detail(self, url: str) -> tuple[bool, str, str | None]:
        host, _port, _path = _validate_https_url(url)
        with self._meta_lock:
            cached = self._cache.get(host)
        if cached is None:
            with self._get_host_lock(host):
                with self._meta_lock:
                    cached = self._cache.get(host)
                if cached is None:
                    cached = self._fetch_and_parse(host)
                    with self._meta_lock:
                        self._cache[host] = cached

        mode, rp, err_class = cached
        if mode in ("access_denied", "robots_unavailable", "robots_crawl_delay_exceeded"):
            return False, mode, err_class
        if rp is not None and not rp.can_fetch(USER_AGENT, url):
            return False, "robots_disallowed", "robots:disallow"
        return True, "ok", None

    def check_allowed(self, url: str) -> tuple[bool, str]:
        allowed, reason, _err_class = self.check_allowed_detail(url)
        return allowed, reason

    def _fetch_and_parse(
        self, host: str
    ) -> tuple[str, urllib.robotparser.RobotFileParser | None, str | None]:
        robots_url = f"https://{host}/robots.txt"

        def _pace_robots_hop(hop_url: str) -> contextlib.AbstractContextManager[None]:
            hop_host, _hp, _hpath = _validate_https_url(hop_url)
            return self._pacer.acquire(hop_host)

        try:
            if self._fetcher is fetch_pinned_https:
                resp = self._fetcher(
                    robots_url,
                    max_bytes=MAX_ROBOTS_BYTES,
                    accept=ROBOTS_ACCEPT,
                    skip_body_statuses=ROBOTS_NO_BODY_STATUSES,
                    hop_guard=_pace_robots_hop,
                )
            else:
                resp = self._fetcher(
                    robots_url,
                    max_bytes=MAX_ROBOTS_BYTES,
                    hop_guard=_pace_robots_hop,
                )
            if resp.status == 200:
                if not _is_plain_text_robots_response(resp):
                    return ("robots_unavailable", None, "robots:non_plain_text")
                text = resp.body.decode("utf-8-sig")
                if _HTML_CHALLENGE_RE.search(text[:2048]):
                    return ("robots_unavailable", None, "robots:html_challenge")
                rp = urllib.robotparser.RobotFileParser()
                rp.parse(text.splitlines())
                delay = rp.crawl_delay(USER_AGENT)
                if delay is not None:
                    if float(delay) > MAX_CRAWL_DELAY_SEC:
                        return ("robots_crawl_delay_exceeded", None, "robots:crawl_delay_exceeded")
                    self._pacer.set_crawl_delay(host, float(delay))
                return ("ok", rp, None)
            if resp.status in (404, 410):
                return ("not_found_allow", None, None)
            if resp.status in (401, 403, 429):
                return ("access_denied", None, f"robots:HTTP_{resp.status}")
            return ("robots_unavailable", None, f"robots:HTTP_{resp.status}")
        except Exception as exc:
            return ("robots_unavailable", None, f"robots:{_normalize_error_class(exc)}")


def _refresh_one_source(
    rec: PersonRecord,
    prev_health: dict[str, Any] | None,
    prev_items: list[dict[str, Any]],
    pacer: _HostPacer,
    robots: _RobotsCache,
    now_iso: str,
    fetcher=fetch_pinned_https,
) -> tuple[dict[str, Any], list[dict[str, Any]], str | None]:
    assert rec.rss_url is not None
    prev_fail = int(prev_health.get("consecutive_failures", 0)) if prev_health else 0
    prev_success = prev_health.get("last_success_at") if prev_health else None
    prev_etag = _safe_header_val(prev_health.get("etag")) if prev_health else None
    prev_last_mod = _safe_header_val(prev_health.get("last_modified")) if prev_health else None
    first_seen_map = {
        str(it["item_id"]): str(it.get("first_seen_at", it.get("fetched_at", now_iso)))
        for it in prev_items
    }

    def _hop_guard(hop_url: str) -> contextlib.AbstractContextManager[None]:
        hop_host, _hp, _hpath = _validate_https_url(hop_url)
        allowed, reason, err_class = robots.check_allowed_detail(hop_url)
        if not allowed:
            raise RobotsPolicyError(reason, f"robots policy denied hop: {reason}", error_class=err_class)
        return pacer.acquire(hop_host)

    try:
        resp = fetcher(
            rec.rss_url,
            etag=prev_etag,
            last_modified=prev_last_mod,
            hop_guard=_hop_guard,
        )
    except RobotsPolicyError as exc:
        status = (
            "access_denied"
            if exc.code == "access_denied"
            else ("robots_disallowed" if exc.code == "robots_disallowed" else "failed")
        )
        return (
            {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "status": status,
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": now_iso,
                "last_success_at": prev_success,
                "http_status": None,
                "etag": prev_etag,
                "last_modified": prev_last_mod,
                "consecutive_failures": prev_fail + 1,
                "stale": True,
                "stale_reason": exc.code,
            },
            prev_items,
            exc.error_class or f"robots:{exc.code}",
        )
    except (FetchSecurityError, FetchSizeError, FetchTimeoutError) as exc:
        failures = prev_fail + 1
        if isinstance(exc, FetchSecurityError):
            reason = "security_rejected"
        elif isinstance(exc, FetchSizeError):
            reason = "size_limit_exceeded"
        else:
            reason = "timeout"
        return (
            {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "status": "failed",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": now_iso,
                "last_success_at": prev_success,
                "http_status": None,
                "etag": prev_etag,
                "last_modified": prev_last_mod,
                "consecutive_failures": failures,
                "stale": True,
                "stale_reason": reason,
            },
            prev_items,
            f"feed:{_normalize_error_class(exc)}",
        )
    except Exception as exc:
        failures = prev_fail + 1
        return (
            {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "status": "failed",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": now_iso,
                "last_success_at": prev_success,
                "http_status": None,
                "etag": prev_etag,
                "last_modified": prev_last_mod,
                "consecutive_failures": failures,
                "stale": failures >= CONSECUTIVE_FAIL_STALE_THRESHOLD or prev_success is None,
                "stale_reason": "feed_failing",
            },
            prev_items,
            f"feed:{_normalize_error_class(exc)}",
        )

    if resp.status == 304:
        return (
            {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "status": "not_modified",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": now_iso,
                "last_success_at": now_iso,
                "http_status": 304,
                "etag": _safe_header_val(resp.headers.get("etag")) or prev_etag,
                "last_modified": _safe_header_val(resp.headers.get("last-modified")) or prev_last_mod,
                "consecutive_failures": 0,
                "stale": False,
                "stale_reason": None,
            },
            prev_items,
            None,
        )

    if resp.status in (401, 403, 429):
        return (
            {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "status": "access_denied",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": now_iso,
                "last_success_at": prev_success,
                "http_status": resp.status,
                "etag": prev_etag,
                "last_modified": prev_last_mod,
                "consecutive_failures": prev_fail + 1,
                "stale": True,
                "stale_reason": "access_denied",
            },
            prev_items,
            f"feed:HTTP_{resp.status}",
        )

    if resp.status != 200:
        failures = prev_fail + 1
        return (
            {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "status": "failed",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": now_iso,
                "last_success_at": prev_success,
                "http_status": resp.status,
                "etag": prev_etag,
                "last_modified": prev_last_mod,
                "consecutive_failures": failures,
                "stale": failures >= CONSECUTIVE_FAIL_STALE_THRESHOLD or prev_success is None,
                "stale_reason": "http_error",
            },
            prev_items,
            f"feed:HTTP_{resp.status}",
        )

    try:
        parsed = parse_feed_metadata(resp.body, base_url=resp.final_url, max_items=MAX_ITEMS_PER_SOURCE)
    except FeedParseError as exc:
        failures = prev_fail + 1
        return (
            {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "status": "failed",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": now_iso,
                "last_success_at": prev_success,
                "http_status": resp.status,
                "etag": prev_etag,
                "last_modified": prev_last_mod,
                "consecutive_failures": failures,
                "stale": True,
                "stale_reason": "invalid_or_unsafe_feed",
            },
            prev_items,
            f"feed:{_normalize_error_class(exc)}",
        )

    new_items: list[dict[str, Any]] = []
    for meta in parsed:
        iid = make_item_id(rec.source_id, meta["canonical_url"])
        new_items.append(
            {
                "item_id": iid,
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "title": meta["title"],
                "canonical_url": meta["canonical_url"],
                "published_at": meta["published_at"],
                "published_at_precision": meta["published_at_precision"],
                "updated_at": meta["updated_at"],
                "fetched_at": now_iso,
                "first_seen_at": first_seen_map.get(iid, now_iso),
                "content_policy": "metadata_only",
            }
        )

    return (
        {
            "source_id": rec.source_id,
            "person_id": rec.person_id,
            "status": "healthy",
            "fetch_policy": rec.fetch_policy,
            "last_checked_at": now_iso,
            "last_success_at": now_iso,
            "http_status": 200,
            "etag": _safe_header_val(resp.headers.get("etag")),
            "last_modified": _safe_header_val(resp.headers.get("last-modified")),
            "consecutive_failures": 0,
            "stale": False,
            "stale_reason": None,
        },
        new_items,
        None,
    )


def _new_snapshot_id(now_dt: dt.datetime) -> str:
    return f"snap_{now_dt.strftime('%Y%m%dT%H%M%S_%fZ')}_{uuid.uuid4().hex[:6]}"


def run_refresh(
    registry: Registry,
    cache_dir: Path,
    *,
    person_ids: list[str] | None = None,
    limit_feeds: int | None = None,
    max_workers: int = MAX_WORKERS,
    dry_run: bool = False,
    fetcher=fetch_pinned_https,
) -> dict[str, Any]:
    """Run a bounded refresh of pre-verified registered HTTPS feeds only."""
    eligible = [r for r in registry.people if r.source_status == "verified_feed" and r.rss_url]
    skipped_non_https = sum(1 for r in registry.people if r.source_status == "verified_feed_non_https")
    if person_ids:
        wanted = {pid.strip() for pid in person_ids}
        unknown = sorted(wanted - set(registry.by_person_id.keys()))
        if unknown:
            raise ValueError(f"Unknown person_id(s): {', '.join(unknown)}")
        eligible = [r for r in eligible if r.person_id in wanted]
    if limit_feeds is not None:
        if limit_feeds < 1:
            raise ValueError("limit_feeds must be >= 1")
        eligible = eligible[:limit_feeds]

    if dry_run:
        return {
            "dry_run": True,
            "eligible_https_feeds": len(eligible),
            "skipped_non_https_feeds": skipped_non_https,
            "selected_source_ids": [r.source_id for r in eligible],
        }

    if not eligible:
        return {
            "snapshot_written": False,
            "attempted_feeds": 0,
            "attempted_statuses": {},
            "attempted_stale_reasons": {},
            "attempted_error_classes": {},
            "skipped_non_https_feeds": skipped_non_https,
        }

    # Fail closed on CacheError: do NOT silently discard corrupt cache or overwrite current.json.
    prev = load_snapshot(cache_dir, registry)
    prev_health_map = dict(prev.health_by_source)
    prev_items_by_source: dict[str, list[dict[str, Any]]] = {}
    for it in prev.items:
        prev_items_by_source.setdefault(str(it["source_id"]), []).append(it)

    now_dt = dt.datetime.now(dt.timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    snapshot_id = _new_snapshot_id(now_dt)

    pacer = _HostPacer(MIN_HOST_SPACING_SEC)
    robots = _RobotsCache(pacer=pacer, fetcher=fetcher)

    workers = max(1, min(max_workers, MAX_WORKERS))
    updated_health: dict[str, dict[str, Any]] = {}
    updated_items: dict[str, list[dict[str, Any]]] = {}
    error_classes: dict[str, int] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(
                _refresh_one_source,
                rec,
                prev_health_map.get(rec.source_id),
                prev_items_by_source.get(rec.source_id, []),
                pacer,
                robots,
                now_iso,
                fetcher,
            ): rec
            for rec in eligible
        }
        for fut in concurrent.futures.as_completed(future_map):
            rec = future_map[fut]
            h_row, s_items, err_cls = fut.result()
            updated_health[rec.source_id] = h_row
            updated_items[rec.source_id] = s_items
            if err_cls:
                error_classes[err_cls] = error_classes.get(err_cls, 0) + 1

    merged_health: list[dict[str, Any]] = []
    merged_items: list[dict[str, Any]] = []
    for rec in registry.people:
        if rec.source_id in updated_health:
            merged_health.append(updated_health[rec.source_id])
            merged_items.extend(updated_items[rec.source_id])
        elif rec.source_id in prev_health_map:
            merged_health.append(prev_health_map[rec.source_id])
            merged_items.extend(prev_items_by_source.get(rec.source_id, []))
        elif rec.source_status == "verified_feed_non_https":
            merged_health.append(
                {
                    "source_id": rec.source_id,
                    "person_id": rec.person_id,
                    "status": "skipped_non_https",
                    "fetch_policy": rec.fetch_policy,
                    "last_checked_at": None,
                    "last_success_at": None,
                    "http_status": None,
                    "etag": None,
                    "last_modified": None,
                    "consecutive_failures": 0,
                    "stale": False,
                    "stale_reason": None,
                }
            )

    merged_health.sort(key=lambda r: r["source_id"])
    merged_items.sort(
        key=lambda it: (
            0 if it.get("published_at") is not None else 1,
            -parse_utc(it["published_at"]).timestamp() if it.get("published_at") else 0.0,
            it["item_id"],
        )
    )

    manifest = write_snapshot_atomic(
        cache_dir=cache_dir,
        snapshot_id=snapshot_id,
        generated_at=now_iso,
        registry_digest=registry.registry_digest,
        items=merged_items,
        health_rows=merged_health,
        collector_version=__version__,
    )
    attempted_statuses: dict[str, int] = {}
    attempted_stale_reasons: dict[str, int] = {}
    for h in updated_health.values():
        st = h["status"]
        attempted_statuses[st] = attempted_statuses.get(st, 0) + 1
        sr = h.get("stale_reason")
        if sr:
            attempted_stale_reasons[sr] = attempted_stale_reasons.get(sr, 0) + 1
    manifest["snapshot_written"] = True
    manifest["attempted_feeds"] = len(updated_health)
    manifest["attempted_statuses"] = dict(sorted(attempted_statuses.items()))
    manifest["attempted_stale_reasons"] = dict(sorted(attempted_stale_reasons.items()))
    manifest["attempted_error_classes"] = dict(sorted(error_classes.items()))
    manifest["skipped_non_https_feeds"] = skipped_non_https
    return manifest


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Explicitly refresh metadata-only updates from pre-verified registered HTTPS RSS/Atom "
            "feeds into the local versioned cache. Rejects arbitrary URLs."
        )
    )
    parser.add_argument("--registry", type=Path, default=None, help="Path to registry/people.json.")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Local cache directory.")
    parser.add_argument(
        "--person-id",
        action="append",
        dest="person_ids",
        default=None,
        help="Limit refresh to specific registered person_id (repeatable).",
    )
    parser.add_argument(
        "--limit-feeds",
        type=int,
        default=None,
        help="Limit refresh to the first N eligible HTTPS feeds.",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=MAX_WORKERS,
        help=f"Max concurrent feed fetches (1..{MAX_WORKERS}).",
    )
    parser.add_argument("--dry-run", action="store_true", help="List eligible feed count without fetching.")
    args = parser.parse_args(argv)

    try:
        registry = load_registry(args.registry)
        cache_dir = (args.cache_dir or default_cache_dir()).expanduser().resolve()
        result = run_refresh(
            registry=registry,
            cache_dir=cache_dir,
            person_ids=args.person_ids,
            limit_feeds=args.limit_feeds,
            max_workers=args.max_workers,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"refresh error: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.dry_run:
        print(
            f"DRY RUN: {result['eligible_https_feeds']} eligible HTTPS feeds selected "
            f"({result['skipped_non_https_feeds']} non-HTTPS skipped)."
        )
    elif not result.get("snapshot_written", True):
        print(
            f"NOOP: 0 eligible HTTPS feeds matched filters "
            f"({result['skipped_non_https_feeds']} non-HTTPS skipped); snapshot unchanged."
        )
    else:
        statuses = result["attempted_statuses"]
        succeeded = statuses.get("healthy", 0) + statuses.get("not_modified", 0)
        prefix = "WARN" if result["attempted_feeds"] > 0 and succeeded == 0 else "OK"
        print(
            f"{prefix}: snapshot={result['snapshot_id']} "
            f"attempted={result['attempted_feeds']} "
            f"succeeded={succeeded} "
            f"statuses={statuses} "
            f"stale_reasons={result['attempted_stale_reasons']} "
            f"error_classes={result['attempted_error_classes']} "
            f"cached_items={result['counts']['items_total']} "
            f"skipped_non_https={result['skipped_non_https_feeds']}"
        )


if __name__ == "__main__":
    main()
