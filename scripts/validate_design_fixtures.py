#!/usr/bin/env python3
"""Offline stdlib-only subset structural checker for Phase 0 schemas, synthetic fixtures, and MCP examples.

NOTE: This implements a lightweight Python stdlib subset of JSON Schema checks
(not a full JSON Schema Draft 2020-12 implementation). Full `jsonschema` validation
runs in Phase 1 CI. Compatible with Python 3.9+. Zero third-party dependencies.
Zero network calls.
Privacy rule: privacy/hygiene scans report ONLY integer counts, never matched strings.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = ROOT / "schemas"
PEOPLE_DIR = ROOT / "examples" / "fixtures" / "people"
SNAPSHOT_DIR = ROOT / "examples" / "fixtures" / "snapshot"
MCP_IO_PATH = ROOT / "examples" / "mcp_tool_io.json"

DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
VERTEX_RE = re.compile(r"vertexaisearch\.cloud\.google\.com", re.IGNORECASE)
RAW_HTML_RE = re.compile(r"<(?:script|div|p|html|body|iframe)\b", re.IGNORECASE)

AFFILIATION_STALE_DAYS = 180


def parse_utc(ts: str) -> dt.datetime:
    """Parse ISO YYYY-MM-DD or RFC 3339 UTC string (Python 3.9 safe)."""
    normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def matches_type(value: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(matches_type(value, t) for t in expected)
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


def validate_node(
    value: Any,
    schema: Dict[str, Any],
    schemas: Dict[str, Dict[str, Any]],
    path: str,
    errors: List[str],
) -> None:
    if "$ref" in schema:
        ref_name = schema["$ref"]
        if ref_name not in schemas:
            errors.append(f"{path}: unresolved $ref {ref_name}")
            return
        validate_node(value, schemas[ref_name], schemas, path, errors)
        return

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")

    if "type" in schema and not matches_type(value, schema["type"]):
        errors.append(f"{path}: expected type {schema['type']!r}, got {type(value).__name__}")
        return

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: string longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{path}: string does not match pattern {schema['pattern']!r}")

    if isinstance(value, int) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: int {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: int {value} > maximum {schema['maximum']}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: array length {len(value)} < minItems {schema['minItems']}")
        if schema.get("uniqueItems"):
            seen = [json.dumps(item, sort_keys=True) for item in value]
            if len(seen) != len(set(seen)):
                errors.append(f"{path}: array items are not unique")
        if "items" in schema:
            for idx, item in enumerate(value):
                validate_node(item, schema["items"], schemas, f"{path}[{idx}]", errors)

    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                errors.append(f"{path}: missing required property {req!r}")
        if schema.get("additionalProperties") is False:
            extras = sorted(set(value.keys()) - set(props.keys()))
            if extras:
                errors.append(f"{path}: unexpected properties {extras}")
        for key, prop_schema in props.items():
            if key in value:
                validate_node(value[key], prop_schema, schemas, f"{path}.{key}", errors)

    for sub in schema.get("allOf", []):
        if "if" in sub and "then" in sub:
            cond_errors: List[str] = []
            validate_node(value, sub["if"], schemas, path, cond_errors)
            if not cond_errors:
                validate_node(value, sub["then"], schemas, path, errors)
        else:
            validate_node(value, sub, schemas, path, errors)


def load_schemas() -> Dict[str, Dict[str, Any]]:
    expected = [
        "person.schema.json",
        "source.schema.json",
        "update_item.schema.json",
        "source_health.schema.json",
        "snapshot_manifest.schema.json",
    ]
    loaded: Dict[str, Dict[str, Any]] = {}
    for name in expected:
        p = SCHEMAS_DIR / name
        assert p.exists(), f"Missing schema: {p}"
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data.get("$schema") == DRAFT_2020_12, f"{name}: wrong $schema"
        assert "$id" in data and "title" in data, f"{name}: missing $id or title"
        loaded[name] = data
    return loaded


def validate_fixtures(
    schemas: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    errors: List[str] = []

    people: List[Dict[str, Any]] = []
    people_by_id: Dict[str, Dict[str, Any]] = {}
    sources_by_id: Dict[str, Dict[str, Any]] = {}

    for p in sorted(PEOPLE_DIR.glob("*.json")):
        person = json.loads(p.read_text(encoding="utf-8"))
        validate_node(person, schemas["person.schema.json"], schemas, p.name, errors)
        assert p.stem == person["person_id"], f"Filename {p.name} != person_id {person['person_id']}"
        assert person["person_id"] not in people_by_id, f"Duplicate person_id {person['person_id']}"
        people.append(person)
        people_by_id[person["person_id"]] = person

        slug = person["person_id"][2:]
        for src in person["sources"]:
            if src["person_id"] != person["person_id"]:
                errors.append(f"{p.name}: source person_id mismatch for {src['source_id']}")
            key = src["feed_url"] or src["site_url"] or f"{person['person_id']}|none"
            expected_sid = f"s_{slug}_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:8]}"
            if src["source_id"] != expected_sid:
                errors.append(f"{p.name}: source_id {src['source_id']} != expected {expected_sid}")
            assert src["source_id"] not in sources_by_id, f"Duplicate source_id {src['source_id']}"
            sources_by_id[src["source_id"]] = src

    items: List[Dict[str, Any]] = json.loads((SNAPSHOT_DIR / "latest_updates.json").read_text(encoding="utf-8"))
    seen_items = set()
    for idx, item in enumerate(items):
        validate_node(item, schemas["update_item.schema.json"], schemas, f"latest_updates[{idx}]", errors)
        expected_iid = f"i_{item['source_id']}_{hashlib.sha256(item['canonical_url'].encode('utf-8')).hexdigest()[:12]}"
        if item["item_id"] != expected_iid:
            errors.append(f"latest_updates[{idx}]: item_id {item['item_id']} != expected {expected_iid}")
        if item["item_id"] in seen_items:
            errors.append(f"latest_updates[{idx}]: duplicate item_id {item['item_id']}")
        seen_items.add(item["item_id"])
        if item["source_id"] not in sources_by_id:
            errors.append(f"latest_updates[{idx}]: unknown source_id {item['source_id']}")
        elif sources_by_id[item["source_id"]]["person_id"] != item["person_id"]:
            errors.append(f"latest_updates[{idx}]: person_id mismatch with source")
        # Validate date strings parse cleanly in Python 3.9
        # Note: published_at == fetched_at can legitimately happen on immediate fetch
        # and is NOT used as proof of date guessing; anti-guessing is enforced in the parser.
        parse_utc(item["fetched_at"])
        parse_utc(item["first_seen_at"])
        if item["published_at"] is not None:
            parse_utc(item["published_at"])
        if item["updated_at"] is not None:
            parse_utc(item["updated_at"])

    health_rows: List[Dict[str, Any]] = json.loads((SNAPSHOT_DIR / "source_health.json").read_text(encoding="utf-8"))
    health_ids = set()
    for idx, row in enumerate(health_rows):
        validate_node(row, schemas["source_health.schema.json"], schemas, f"source_health[{idx}]", errors)
        if row["source_id"] not in sources_by_id:
            errors.append(f"source_health[{idx}]: unknown source_id {row['source_id']}")
        elif sources_by_id[row["source_id"]]["person_id"] != row["person_id"]:
            errors.append(f"source_health[{idx}]: person_id mismatch with source")
        health_ids.add(row["source_id"])
        parse_utc(row["last_checked_at"])
        if row["last_success_at"] is not None:
            parse_utc(row["last_success_at"])
    if health_ids != set(sources_by_id.keys()):
        errors.append("source_health does not cover exact set of registered sources")

    manifest: Dict[str, Any] = json.loads((SNAPSHOT_DIR / "manifest.json").read_text(encoding="utf-8"))
    validate_node(manifest, schemas["snapshot_manifest.schema.json"], schemas, "manifest.json", errors)
    parse_utc(manifest["generated_at"])

    expected_counts = {
        "people_total": len(people),
        "sources_total": len(sources_by_id),
        "verified_feeds_total": sum(1 for s in sources_by_id.values() if s["status"] == "verified_feed"),
        "items_total": len(items),
        "unhealthy_sources_total": sum(1 for h in health_rows if h["stale"]),
    }
    if manifest["counts"] != expected_counts:
        errors.append(f"manifest counts {manifest['counts']} != actual {expected_counts}")

    for art in manifest["artifacts"]:
        art_path = ROOT / art["path"]
        if not art_path.exists():
            errors.append(f"manifest artifact missing: {art['path']}")
            continue
        raw = art_path.read_bytes()
        if len(raw) != art["bytes"]:
            errors.append(f"manifest bytes mismatch for {art['path']}: {len(raw)} != {art['bytes']}")
        digest = hashlib.sha256(raw).hexdigest()
        if digest != art["sha256"]:
            errors.append(f"manifest sha256 mismatch for {art['path']}")

    if errors:
        raise AssertionError("Validation errors:\n  - " + "\n  - ".join(errors))

    return people, items, health_rows, manifest


def privacy_and_hygiene_scan() -> Dict[str, int]:
    """Count-only scan across docs, schemas, and fixtures. Never echoes matched values."""
    targets: List[Path] = []
    for rel in ("README.md", "DESIGN.md", "POLICIES.md", "ROADMAP.md", "docs/DESIGN_PROPOSAL.md"):
        p = ROOT / rel
        if p.exists():
            targets.append(p)
    targets.extend(sorted(SCHEMAS_DIR.glob("*.json")))
    targets.extend(sorted((ROOT / "examples").rglob("*.json")))

    counts = {
        "files_scanned": len(targets),
        "emails": 0,
        "phones": 0,
        "vertexaisearch_urls": 0,
        "raw_html_tags": 0,
    }
    for p in targets:
        text = p.read_text(encoding="utf-8")
        counts["emails"] += len(EMAIL_RE.findall(text))
        counts["phones"] += len(PHONE_RE.findall(text))
        counts["vertexaisearch_urls"] += len(VERTEX_RE.findall(text))
        counts["raw_html_tags"] += len(RAW_HTML_RE.findall(text))

    nonzero = {k: v for k, v in counts.items() if k != "files_scanned" and v > 0}
    if nonzero:
        raise AssertionError(f"Privacy/hygiene scan found disallowed matches (count-only): {nonzero}")
    return counts


def verify_opml_round_trip(people: List[Dict[str, Any]]) -> int:
    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = "Frontier AI Researchers — Synthetic Fixture Feeds"
    body = ET.SubElement(opml, "body")

    feed_count = 0
    for person in sorted(people, key=lambda r: r["person_id"]):
        for src in person["sources"]:
            if src["status"] == "verified_feed" and src["feed_url"]:
                ET.SubElement(
                    body,
                    "outline",
                    {
                        "type": "rss",
                        "text": person["canonical_name"],
                        "title": person["canonical_name"],
                        "xmlUrl": src["feed_url"],
                        "htmlUrl": src["site_url"] or "",
                    },
                )
                feed_count += 1

    xml_bytes = ET.tostring(opml, encoding="utf-8", xml_declaration=True)
    reparsed = ET.fromstring(xml_bytes)
    outlines = [el for el in reparsed.iter("outline") if el.attrib.get("xmlUrl")]
    assert reparsed.attrib.get("version") == "2.0", "OPML version != 2.0"
    assert len(outlines) == feed_count == 2, f"Expected 2 verified_feed OPML outlines, got {len(outlines)}"
    return len(outlines)


class ReferenceQueryEngine:
    """In-memory SQLite reference engine matching DESIGN.md MCP tool semantics."""

    def __init__(
        self,
        people: List[Dict[str, Any]],
        items: List[Dict[str, Any]],
        health_rows: List[Dict[str, Any]],
        manifest: Dict[str, Any],
        as_of_utc: str,
    ) -> None:
        self.manifest = manifest
        self.as_of = parse_utc(as_of_utc)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self._load(people, items, health_rows)

    def _is_affiliation_stale(self, evidence_checked_at: str) -> bool:
        delta = self.as_of.date() - dt.date.fromisoformat(evidence_checked_at)
        return delta.days > AFFILIATION_STALE_DAYS

    def _is_snapshot_stale(self) -> bool:
        gen = parse_utc(self.manifest["generated_at"])
        return (self.as_of - gen).total_seconds() > self.manifest["staleness_sla_hours"] * 3600

    @staticmethod
    def _encode_cursor(offset: int, snapshot_id: str) -> str:
        raw = json.dumps({"offset": offset, "snapshot_id": snapshot_id}, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 100:
            raise ValueError("INVALID_LIMIT: limit must be an integer between 1 and 100")

    def _decode_cursor(self, cursor: str, total_matched: int) -> int:
        try:
            pad = "=" * (-len(cursor) % 4)
            payload = json.loads(base64.urlsafe_b64decode(cursor + pad).decode("utf-8"))
        except Exception as exc:
            raise ValueError("INVALID_CURSOR: malformed cursor token") from exc
        if not isinstance(payload, dict) or set(payload.keys()) != {"offset", "snapshot_id"}:
            raise ValueError("INVALID_CURSOR: unexpected cursor fields")
        if payload["snapshot_id"] != self.manifest["snapshot_id"]:
            raise ValueError("SNAPSHOT_MISMATCH: cursor belongs to a different snapshot_id")
        offset = payload["offset"]
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("INVALID_CURSOR: offset must be a non-negative integer")
        if total_matched == 0 and offset > 0:
            raise ValueError("INVALID_CURSOR: offset out of range for empty result set")
        if total_matched > 0 and offset >= total_matched:
            raise ValueError("INVALID_CURSOR: offset out of range")
        return offset

    def _load(
        self,
        people: List[Dict[str, Any]],
        items: List[Dict[str, Any]],
        health_rows: List[Dict[str, Any]],
    ) -> None:
        c = self.conn.cursor()
        c.executescript(
            """
            CREATE TABLE people (
                person_id TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                aliases_json TEXT NOT NULL,
                role_track TEXT NOT NULL,
                topics_json TEXT NOT NULL,
                qa_status TEXT NOT NULL,
                evidence_checked_at TEXT NOT NULL
            );
            CREATE TABLE affiliations (
                person_id TEXT NOT NULL,
                ord INTEGER NOT NULL,
                org_id TEXT NOT NULL,
                status TEXT NOT NULL,
                confidence TEXT NOT NULL,
                role_title TEXT NOT NULL,
                team_or_group TEXT,
                evidence_url TEXT NOT NULL,
                evidence_checked_at TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT
            );
            CREATE TABLE sources (
                source_id TEXT PRIMARY KEY,
                person_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                hosting_type TEXT NOT NULL,
                site_url TEXT,
                feed_url TEXT,
                status TEXT NOT NULL,
                fetch_policy TEXT NOT NULL
            );
            CREATE TABLE source_health (
                source_id TEXT PRIMARY KEY,
                person_id TEXT NOT NULL,
                status TEXT NOT NULL,
                last_checked_at TEXT NOT NULL,
                last_success_at TEXT,
                http_status INTEGER,
                consecutive_failures INTEGER NOT NULL,
                stale INTEGER NOT NULL,
                stale_reason TEXT,
                fetch_policy TEXT NOT NULL
            );
            CREATE TABLE items (
                item_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                person_id TEXT NOT NULL,
                title TEXT NOT NULL,
                canonical_url TEXT NOT NULL,
                published_at TEXT,
                published_sort TEXT,
                published_at_precision TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                topics_json TEXT NOT NULL,
                content_policy TEXT NOT NULL
            );
            """
        )
        for p in people:
            c.execute(
                "INSERT INTO people VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    p["person_id"],
                    p["canonical_name"],
                    json.dumps(p["aliases"]),
                    p["role_track"],
                    json.dumps(p["topics"]),
                    p["record_provenance"]["qa_status"],
                    p["record_provenance"]["evidence_checked_at"],
                ),
            )
            for idx, aff in enumerate(p["affiliations"]):
                c.execute(
                    "INSERT INTO affiliations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        p["person_id"],
                        idx,
                        aff["org_id"],
                        aff["status"],
                        aff["confidence"],
                        aff["role_title"],
                        aff["team_or_group"],
                        aff["evidence_url"],
                        aff["evidence_checked_at"],
                        aff.get("start_date"),
                        aff.get("end_date"),
                    ),
                )
            for src in p["sources"]:
                c.execute(
                    "INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        src["source_id"],
                        src["person_id"],
                        src["kind"],
                        src["hosting_type"],
                        src["site_url"],
                        src["feed_url"],
                        src["status"],
                        src["fetch_policy"],
                    ),
                )
        for h in health_rows:
            c.execute(
                "INSERT INTO source_health VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    h["source_id"],
                    h["person_id"],
                    h["status"],
                    h["last_checked_at"],
                    h["last_success_at"],
                    h["http_status"],
                    h["consecutive_failures"],
                    1 if h["stale"] else 0,
                    h["stale_reason"],
                    h["fetch_policy"],
                ),
            )
        for it in items:
            pub_sort = None
            if it["published_at"] is not None:
                pub_sort = parse_utc(it["published_at"]).strftime("%Y-%m-%dT%H:%M:%SZ")
            c.execute(
                "INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    it["item_id"],
                    it["source_id"],
                    it["person_id"],
                    it["title"],
                    it["canonical_url"],
                    it["published_at"],
                    pub_sort,
                    it["published_at_precision"],
                    it["fetched_at"],
                    json.dumps(it["topics"]),
                    it["content_policy"],
                ),
            )
        self.conn.commit()

    def reject_if_arbitrary_url(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if "url" in params or "feed_url" in params:
            return {
                "code": "UNSUPPORTED_PARAMETER",
                "message": "Arbitrary URL fetching is disabled. Query registered people and sources by ID, company, role_track, or topic.",
            }
        return None

    def list_people(
        self,
        company: Optional[str] = None,
        role_track: Optional[str] = None,
        query: Optional[str] = None,
        affiliation_status: Optional[str] = None,
        limit: int = 20,
        cursor: Optional[str] = None,
    ) -> Dict[str, Any]:
        sql = """
            SELECT p.person_id, p.canonical_name, p.role_track, p.topics_json,
                   a.org_id, a.status AS aff_status, a.confidence, a.role_title, a.evidence_checked_at
            FROM people p
            JOIN affiliations a ON a.person_id = p.person_id
            WHERE 1=1
        """
        args: List[Any] = []
        if company:
            sql += " AND a.org_id = ?"
            args.append(company)
        if role_track:
            sql += " AND p.role_track = ?"
            args.append(role_track)
        if affiliation_status:
            sql += " AND a.status = ?"
            args.append(affiliation_status)
        if query:
            sql += " AND LOWER(p.canonical_name) LIKE ?"
            args.append(f"%{query.lower()}%")
        sql += " ORDER BY p.person_id ASC, a.ord ASC"
        rows = self.conn.execute(sql, args).fetchall()

        seen = set()
        matched = []
        for r in rows:
            if r["person_id"] in seen:
                continue
            seen.add(r["person_id"])
            srcs = self.conn.execute(
                "SELECT status FROM sources WHERE person_id = ? ORDER BY source_id ASC",
                (r["person_id"],),
            ).fetchall()
            statuses = [s["status"] for s in srcs]
            matched.append(
                {
                    "person_id": r["person_id"],
                    "canonical_name": r["canonical_name"],
                    "role_track": r["role_track"],
                    "topics": json.loads(r["topics_json"]),
                    "matching_affiliation": {
                        "org_id": r["org_id"],
                        "status": r["aff_status"],
                        "confidence": r["confidence"],
                        "role_title": r["role_title"],
                        "evidence_checked_at": r["evidence_checked_at"],
                        "affiliation_stale": self._is_affiliation_stale(r["evidence_checked_at"]),
                    },
                    "source_statuses": statuses,
                    "verified_feed_count": sum(1 for st in statuses if st == "verified_feed"),
                }
            )
        self._validate_limit(limit)
        offset = self._decode_cursor(cursor, len(matched)) if cursor else 0
        page = matched[offset : offset + limit]
        next_cursor = (
            self._encode_cursor(offset + limit, self.manifest["snapshot_id"])
            if offset + limit < len(matched)
            else None
        )
        return {
            "snapshot_id": self.manifest["snapshot_id"],
            "total_matched": len(matched),
            "items": page,
            "next_cursor": next_cursor,
        }

    def get_person(self, person_id: str) -> Dict[str, Any]:
        p = self.conn.execute("SELECT * FROM people WHERE person_id = ?", (person_id,)).fetchone()
        assert p is not None, f"Unknown person_id: {person_id}"
        affs = self.conn.execute(
            "SELECT * FROM affiliations WHERE person_id = ? ORDER BY ord ASC", (person_id,)
        ).fetchall()
        srcs = self.conn.execute(
            """
            SELECT s.source_id, s.kind, s.hosting_type, s.site_url, s.feed_url, s.status,
                   h.status AS health_status, h.last_checked_at, h.last_success_at, h.stale, h.stale_reason
            FROM sources s
            JOIN source_health h ON h.source_id = s.source_id
            WHERE s.person_id = ?
            ORDER BY s.source_id ASC
            """,
            (person_id,),
        ).fetchall()
        return {
            "snapshot_id": self.manifest["snapshot_id"],
            "person_id": p["person_id"],
            "canonical_name": p["canonical_name"],
            "aliases": json.loads(p["aliases_json"]),
            "role_track": p["role_track"],
            "topics": json.loads(p["topics_json"]),
            "affiliations": [
                {
                    "org_id": a["org_id"],
                    "status": a["status"],
                    "confidence": a["confidence"],
                    "role_title": a["role_title"],
                    "team_or_group": a["team_or_group"],
                    "evidence_url": a["evidence_url"],
                    "evidence_checked_at": a["evidence_checked_at"],
                    "start_date": a["start_date"],
                    "end_date": a["end_date"],
                    "affiliation_stale": self._is_affiliation_stale(a["evidence_checked_at"]),
                }
                for a in affs
            ],
            "sources": [
                {
                    "source_id": s["source_id"],
                    "kind": s["kind"],
                    "hosting_type": s["hosting_type"],
                    "site_url": s["site_url"],
                    "feed_url": s["feed_url"],
                    "status": s["status"],
                    "health_status": s["health_status"],
                    "last_checked_at": s["last_checked_at"],
                    "last_success_at": s["last_success_at"],
                    "stale": bool(s["stale"]),
                    "stale_reason": s["stale_reason"],
                }
                for s in srcs
            ],
            "qa_status": p["qa_status"],
            "evidence_checked_at": p["evidence_checked_at"],
        }

    def latest_updates(
        self,
        person_id: Optional[str] = None,
        company: Optional[str] = None,
        role_track: Optional[str] = None,
        topic: Optional[str] = None,
        affiliation_status: Optional[str] = None,
        days: Optional[int] = None,
        limit: int = 20,
        cursor: Optional[str] = None,
    ) -> Dict[str, Any]:
        sql = """
            SELECT i.*, p.canonical_name, p.role_track, h.stale AS source_stale, h.stale_reason AS source_stale_reason
            FROM items i
            JOIN people p ON p.person_id = i.person_id
            JOIN source_health h ON h.source_id = i.source_id
            WHERE 1=1
        """
        args: List[Any] = []
        if person_id:
            sql += " AND i.person_id = ?"
            args.append(person_id)
        if role_track:
            sql += " AND p.role_track = ?"
            args.append(role_track)
        if company or affiliation_status:
            clauses = ["a.person_id = i.person_id"]
            if company:
                clauses.append("a.org_id = ?")
                args.append(company)
            if affiliation_status:
                clauses.append("a.status = ?")
                args.append(affiliation_status)
            sql += f" AND EXISTS (SELECT 1 FROM affiliations a WHERE {' AND '.join(clauses)})"
        if days is not None:
            cutoff = (self.as_of - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            sql += " AND i.published_sort IS NOT NULL AND i.published_sort >= ?"
            args.append(cutoff)
        sql += " ORDER BY (i.published_sort IS NULL) ASC, i.published_sort DESC, i.fetched_at DESC, i.item_id ASC"
        rows = self.conn.execute(sql, args).fetchall()

        matched = []
        for r in rows:
            topics = json.loads(r["topics_json"])
            if topic and topic not in topics:
                continue
            matched.append(
                {
                    "item_id": r["item_id"],
                    "source_id": r["source_id"],
                    "person_id": r["person_id"],
                    "canonical_name": r["canonical_name"],
                    "title": r["title"],
                    "canonical_url": r["canonical_url"],
                    "published_at": r["published_at"],
                    "published_at_precision": r["published_at_precision"],
                    "fetched_at": r["fetched_at"],
                    "source_stale": bool(r["source_stale"]),
                    "source_stale_reason": r["source_stale_reason"],
                    "topics": topics,
                }
            )
        self._validate_limit(limit)
        offset = self._decode_cursor(cursor, len(matched)) if cursor else 0
        page = matched[offset : offset + limit]
        next_cursor = (
            self._encode_cursor(offset + limit, self.manifest["snapshot_id"])
            if offset + limit < len(matched)
            else None
        )
        return {
            "snapshot_id": self.manifest["snapshot_id"],
            "total_matched": len(matched),
            "items": page,
            "next_cursor": next_cursor,
            "snapshot_stale": self._is_snapshot_stale(),
            "content_policy": "metadata_only",
        }

    def get_source_health(
        self,
        source_id: Optional[str] = None,
        status: Optional[str] = None,
        stale_only: bool = False,
        limit: int = 20,
        cursor: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._validate_limit(limit)
        sql = "SELECT * FROM source_health WHERE 1=1"
        args: List[Any] = []
        if source_id:
            sql += " AND source_id = ?"
            args.append(source_id)
        if status:
            sql += " AND status = ?"
            args.append(status)
        if stale_only:
            sql += " AND stale = 1"
        sql += " ORDER BY source_id ASC"
        rows = self.conn.execute(sql, args).fetchall()
        offset = self._decode_cursor(cursor, len(rows)) if cursor else 0
        page = rows[offset : offset + limit]
        next_cursor = (
            self._encode_cursor(offset + limit, self.manifest["snapshot_id"])
            if offset + limit < len(rows)
            else None
        )
        return {
            "snapshot_id": self.manifest["snapshot_id"],
            "snapshot_generated_at": self.manifest["generated_at"],
            "staleness_sla_hours": self.manifest["staleness_sla_hours"],
            "total_matched": len(rows),
            "sources": [
                {
                    "source_id": r["source_id"],
                    "person_id": r["person_id"],
                    "status": r["status"],
                    "last_checked_at": r["last_checked_at"],
                    "last_success_at": r["last_success_at"],
                    "http_status": r["http_status"],
                    "consecutive_failures": r["consecutive_failures"],
                    "stale": bool(r["stale"]),
                    "stale_reason": r["stale_reason"],
                    "fetch_policy": r["fetch_policy"],
                }
                for r in page
            ],
            "next_cursor": next_cursor,
        }


def verify_mcp_examples(
    people: List[Dict[str, Any]],
    items: List[Dict[str, Any]],
    health_rows: List[Dict[str, Any]],
    manifest: Dict[str, Any],
) -> int:
    mcp_io = json.loads(MCP_IO_PATH.read_text(encoding="utf-8"))
    engine = ReferenceQueryEngine(people, items, health_rows, manifest, mcp_io["as_of_utc"])
    tools = mcp_io["tools"]

    checks = [
        ("list_people", engine.list_people(**tools["list_people"]["request"]), tools["list_people"]["response"]),
        ("get_person", engine.get_person(**tools["get_person"]["request"]), tools["get_person"]["response"]),
        (
            "latest_updates",
            engine.latest_updates(**tools["latest_updates"]["request"]),
            tools["latest_updates"]["response"],
        ),
        (
            "latest_updates_page2_and_unknown_date",
            engine.latest_updates(**tools["latest_updates_page2_and_unknown_date"]["request"]),
            tools["latest_updates_page2_and_unknown_date"]["response"],
        ),
        (
            "get_source_health",
            engine.get_source_health(**tools["get_source_health"]["request"]),
            tools["get_source_health"]["response"],
        ),
    ]
    for name, actual, expected in checks:
        assert actual == expected, f"MCP example mismatch for {name}:\nACTUAL:   {actual}\nEXPECTED: {expected}"

    # Verify strict days window excludes unknown published_at items
    window_30 = engine.latest_updates(days=30)
    assert window_30["total_matched"] == 3, f"Expected 3 dated items in 30d window, got {window_30['total_matched']}"

    # Verify arbitrary URL parameter is rejected
    err = engine.reject_if_arbitrary_url(tools["rejected_arbitrary_url_error"]["request"])
    assert err == tools["rejected_arbitrary_url_error"]["error"], f"URL rejection mismatch: {err}"

    # Verify strict cursor & limit guardrails
    def expect_value_error(fn, expected_prefix: str) -> None:
        try:
            fn()
        except ValueError as exc:
            assert str(exc).startswith(expected_prefix), f"Expected {expected_prefix}, got {exc}"
        else:
            raise AssertionError(f"Expected ValueError({expected_prefix}), but call succeeded")

    bad_snap_cursor = engine._encode_cursor(0, "snap_20260101T000000Z_other")
    neg_cursor = engine._encode_cursor(-1, manifest["snapshot_id"])
    oor_cursor = engine._encode_cursor(99, manifest["snapshot_id"])
    expect_value_error(lambda: engine.latest_updates(cursor="!!!not-base64!!!"), "INVALID_CURSOR")
    expect_value_error(lambda: engine.latest_updates(cursor=bad_snap_cursor), "SNAPSHOT_MISMATCH")
    expect_value_error(lambda: engine.list_people(cursor=neg_cursor), "INVALID_CURSOR")
    expect_value_error(lambda: engine.get_source_health(cursor=oor_cursor), "INVALID_CURSOR")
    expect_value_error(lambda: engine.get_source_health(limit=101), "INVALID_LIMIT")

    return len(checks) + 7


def main() -> int:
    schemas = load_schemas()
    people, items, health_rows, manifest = validate_fixtures(schemas)
    privacy_counts = privacy_and_hygiene_scan()
    opml_feeds = verify_opml_round_trip(people)
    mcp_checks = verify_mcp_examples(people, items, health_rows, manifest)

    print("PASS: Phase 0 offline design validation succeeded (subset stdlib checker)")
    print(f"  Schema files checked (subset, full jsonschema in Phase 1 CI): {len(schemas)}")
    print(
        f"  Synthetic fixtures: {len(people)} people, "
        f"{manifest['counts']['sources_total']} sources ({opml_feeds} verified_feed OPML round-trip), "
        f"{len(items)} items, {len(health_rows)} health records"
    )
    print(f"  Privacy/hygiene scan (count-only): {privacy_counts}")
    print(f"  SQLite :memory: MCP parity, cursor & limit guard checks passed: {mcp_checks}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
