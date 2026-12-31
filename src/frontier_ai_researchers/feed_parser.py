"""Safe, metadata-only RSS 2.0 / Atom 1.0 / RSS 1.0 XML feed parser (pure stdlib).

Security & data-minimization guarantees:
- Rejects real DOCTYPE / ENTITY / external-entity declarations via Expat handlers before
  expansion (in UTF-8/UTF-16/UTF-32), without false-positiving on `<!DOCTYPE html>` strings
  inside `<description>` or `<![CDATA[...]]>`.
- Decodes UTF-8 payloads with `utf-8-sig` (handles leading UTF-8 BOM cleanly).
- Strips HTML tags (including stray unclosed tags) and suppresses `<script>`/`<style>` inner
  text; plain-text titles <= 300 chars.
- Canonicalizes public https:// port-443 URLs only, rejecting oversized links, control chars,
  malformed ports, private/multicast/reserved/NAT64 IP literals, and credential-like query params.
- Never fabricates dates from fetched_at and never invents UTC for naive datetimes with a time
  component (naive datetimes become published_at=None, precision="unknown").
- Discards all article bodies, descriptions, summaries, and raw HTML immediately.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import html
import ipaddress
import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

MAX_TITLE_LEN = 300
MAX_URL_LEN = 2048
MAX_ITEMS_PER_SOURCE = 25
_STRAY_HTML_TAG_RE = re.compile(r"<\s*/?\s*(?:script|div|p|html|body|iframe|style)\b", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "fbclid",
        "gclid",
        "ref",
        "mc_cid",
        "mc_eid",
    }
)
_CREDENTIAL_PARAMS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "key",
        "api_key",
        "apikey",
        "password",
        "passwd",
        "secret",
        "auth",
        "authorization",
        "sig",
        "signature",
        "session",
        "sessionid",
        "cookie",
    }
)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NAT64_NETS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


class FeedParseError(ValueError):
    """Raised when feed XML is unsafe (DTD/XXE) or malformed."""


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._suppress_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style"):
            self._suppress_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._suppress_depth > 0:
            self._suppress_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._suppress_depth == 0:
            self.parts.append(data)


def _is_disallowed_ip_literal(host: str) -> bool:
    if "%" in host:
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.version == 6:
        if (
            getattr(addr, "scope_id", None)
            or addr.ipv4_mapped is not None
            or addr.sixtofour is not None
            or addr.teredo is not None
            or any(addr in net for net in _NAT64_NETS)
        ):
            return True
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


def clean_plain_text(raw: str | None, max_len: int = MAX_TITLE_LEN) -> str:
    if not raw:
        return ""
    extractor = _TextExtractor()
    try:
        extractor.feed(raw)
        extractor.close()
        text = "".join(extractor.parts)
    except Exception:
        text = html.unescape(raw)
    text = _STRAY_HTML_TAG_RE.sub(" ", text)
    text = _CONTROL_CHAR_RE.sub(" ", text)
    collapsed = " ".join(text.split())
    if len(collapsed) > max_len:
        return collapsed[: max_len - 1].rstrip() + "…"
    return collapsed


def canonicalize_item_url(raw_url: str | None, base_url: str) -> str | None:
    if not raw_url or not isinstance(raw_url, str):
        return None
    stripped = raw_url.strip()
    if not stripped or len(stripped) > MAX_URL_LEN:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in stripped):
        return None
    try:
        joined = urljoin(base_url, stripped)
        if len(joined) > MAX_URL_LEN:
            return None
        parts = urlsplit(joined)
        port = parts.port
    except ValueError:
        return None

    if parts.scheme.lower() != "https" or not parts.hostname:
        return None
    if parts.username or parts.password:
        return None
    if port is not None and port != 443:
        return None
    hostname = parts.hostname.lower()
    if "." not in hostname or hostname == "localhost" or "%" in hostname:
        return None
    if _is_disallowed_ip_literal(hostname):
        return None

    filtered_q: list[tuple[str, str]] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        kl = k.lower()
        if kl in _CREDENTIAL_PARAMS:
            return None
        if kl in _TRACKING_PARAMS:
            continue
        filtered_q.append((k, v))

    query = urlencode(filtered_q, doseq=True)
    path = parts.path or "/"
    canon = urlunsplit(("https", hostname, path, query, ""))
    if len(canon) > MAX_URL_LEN:
        return None
    return canon


def parse_reported_date(raw: str | None) -> tuple[str | None, str]:
    """Parse feed-reported timestamp without inventing dates or timezones.

    - Pure `YYYY-MM-DD` -> `(value, "date_only")`
    - Explicit timezone-aware ISO 8601 / RFC 2822 -> `(utc_iso, "exact")`
    - Missing, unparseable, or naive date+time without timezone -> `(None, "unknown")`
    """
    if not raw or not raw.strip():
        return None, "unknown"
    text = raw.strip()

    if _DATE_ONLY_RE.match(text):
        try:
            dt.date.fromisoformat(text)
            return text, "date_only"
        except ValueError:
            return None, "unknown"

    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = dt.datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is None:
            return None, "unknown"
        return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "exact"
    except ValueError:
        pass

    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            return None, "unknown"
        return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "exact"
    except Exception:
        return None, "unknown"


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def _child_text(elem: ET.Element, names: tuple[str, ...]) -> str | None:
    for child in elem:
        if _local_name(child.tag) in names:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return None


def _atom_link(entry: ET.Element) -> str | None:
    fallback: str | None = None
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = child.attrib.get("href", "").strip()
        if not href:
            continue
        rel = child.attrib.get("rel", "alternate").lower()
        if rel == "alternate":
            return href
        if fallback is None:
            fallback = href
    return fallback


def _decode_xml_bytes(raw_bytes: bytes) -> str:
    # Check 4-byte UTF-32 BOMs BEFORE 2-byte UTF-16 BOMs so UTF-32 LE is not shadowed.
    if raw_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw_bytes.decode("utf-32", errors="replace")
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16", errors="replace")
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="replace")


def _safe_xml_fromstring(raw_bytes: bytes) -> ET.Element:
    """Validate XML via Expat DTD/entity handlers before calling ET.fromstring.

    Using an explicit `xml.parsers.expat.ParserCreate()` pass ensures handlers always
    run even when `xml.etree.ElementTree.XMLParser` uses the C `_elementtree` backend
    (which does not expose `.parser`).
    """
    xml_text = _decode_xml_bytes(raw_bytes)
    checker = expat.ParserCreate()

    def _reject_dtd(*_args: Any, **_kwargs: Any) -> int:
        raise FeedParseError("XML payload rejected: DOCTYPE or ENTITY declarations are forbidden.")

    checker.StartDoctypeDeclHandler = _reject_dtd
    checker.EntityDeclHandler = _reject_dtd
    checker.UnparsedEntityDeclHandler = _reject_dtd
    checker.ExternalEntityRefHandler = _reject_dtd
    try:
        checker.Parse(xml_text, True)
    except FeedParseError:
        raise
    except expat.ExpatError as exc:
        raise FeedParseError(f"Malformed feed XML: {exc}") from exc

    try:
        return ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise FeedParseError(f"Malformed feed XML: {exc}") from exc


def parse_feed_metadata(
    raw_bytes: bytes,
    base_url: str,
    max_items: int = MAX_ITEMS_PER_SOURCE,
) -> list[dict[str, Any]]:
    """Parse RSS/Atom bytes into bounded metadata-only dicts (no bodies/HTML)."""
    root = _safe_xml_fromstring(raw_bytes)

    root_name = _local_name(root.tag)
    entries: list[ET.Element] = []
    if root_name == "feed":
        entries = [el for el in root if _local_name(el.tag) == "entry"]
    elif root_name == "rss":
        for ch in root:
            if _local_name(ch.tag) == "channel":
                entries.extend(el for el in ch if _local_name(el.tag) == "item")
    elif root_name == "rdf":
        entries = [el for el in root if _local_name(el.tag) == "item"]
    else:
        raise FeedParseError(f"Unsupported feed root element: {root_name!r}")

    results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for entry in entries:
        raw_title = _child_text(entry, ("title",))
        title = clean_plain_text(raw_title)
        if not title:
            continue

        if root_name == "feed":
            raw_link = _atom_link(entry)
            pub_raw = _child_text(entry, ("published",))
            upd_raw = _child_text(entry, ("updated",))
        else:
            raw_link = _child_text(entry, ("link",))
            pub_raw = _child_text(entry, ("pubdate", "date"))
            upd_raw = _child_text(entry, ("updated", "modified"))

        canonical_url = canonicalize_item_url(raw_link, base_url)
        if canonical_url is None or canonical_url in seen_urls:
            continue
        seen_urls.add(canonical_url)

        published_at, precision = parse_reported_date(pub_raw)
        updated_at, _ = parse_reported_date(upd_raw)

        results.append(
            {
                "title": title,
                "canonical_url": canonical_url,
                "published_at": published_at,
                "published_at_precision": precision,
                "updated_at": updated_at,
                "content_policy": "metadata_only",
            }
        )
        if len(results) >= max_items:
            break

    return results
