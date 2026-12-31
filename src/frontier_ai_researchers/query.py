"""Pure stdlib read-only query engine over the real curated registry and local cache.

Zero network imports or outbound requests. Strictly enforces:
- explicit `not_collected` state when no local snapshot exists
- separation between registry `checked_on`/`snapshot_date` and feed freshness
- bounded pagination (`limit` 1..100, default 20)
- opaque cursors bound to BOTH `snapshot_id` AND canonical `query_hash`
- rejection of unknown/arbitrary URL parameters
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
from typing import Any

from .cache import LoadedSnapshot, load_snapshot
from .registry import PersonRecord, Registry

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_DAYS = 3650


class QueryError(ValueError):
    """Structured query error mapped cleanly to MCP tool errors."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def parse_utc(ts: str) -> dt.datetime:
    normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _hash_query(tool: str, filters: dict[str, Any]) -> str:
    canonical = json.dumps({"tool": tool, "filters": filters}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _encode_cursor(offset: int, snapshot_id: str, query_hash: str) -> str:
    payload = json.dumps(
        {"offset": offset, "snapshot_id": snapshot_id, "query_hash": query_hash},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _reject_extra(extra: dict[str, Any]) -> None:
    if not extra:
        return
    keys = ", ".join(sorted(extra.keys()))
    raise QueryError(
        "UNSUPPORTED_PARAMETER",
        f"Unsupported parameter(s): {keys}. Arbitrary URL fetching is disabled; query registered IDs and filters only.",
    )


def _validate_limit(limit: Any) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > MAX_LIMIT:
        raise QueryError("INVALID_LIMIT", f"limit must be an integer between 1 and {MAX_LIMIT}.")
    return limit


class QueryEngine:
    """Offline read-only query engine over `Registry` + `LoadedSnapshot`."""

    def __init__(
        self,
        registry: Registry,
        snapshot: LoadedSnapshot,
        now_utc: dt.datetime | None = None,
    ) -> None:
        self.registry = registry
        self.snapshot = snapshot
        self._fixed_now = now_utc

    @classmethod
    def from_paths(cls, registry: Registry, cache_dir: Any) -> QueryEngine:
        snapshot = load_snapshot(cache_dir, registry)
        return cls(registry=registry, snapshot=snapshot)

    def _now(self) -> dt.datetime:
        return self._fixed_now or _utc_now()

    def _snapshot_stale(self) -> bool | None:
        if self.snapshot.collection_state != "collected" or self.snapshot.generated_at is None:
            return None
        gen = parse_utc(self.snapshot.generated_at)
        return (self._now() - gen).total_seconds() > self.snapshot.staleness_sla_hours * 3600

    def _decode_cursor(self, cursor: str, total_matched: int, expected_query_hash: str) -> int:
        if not isinstance(cursor, str) or not cursor:
            raise QueryError("INVALID_CURSOR", "Cursor must be a non-empty string.")
        try:
            pad = "=" * (-len(cursor) % 4)
            decoded = base64.urlsafe_b64decode(cursor.encode("ascii") + pad.encode("ascii"))
            payload = json.loads(decoded.decode("utf-8"))
        except Exception as exc:
            raise QueryError("INVALID_CURSOR", "Malformed cursor token.") from exc

        if not isinstance(payload, dict) or set(payload.keys()) != {
            "offset",
            "snapshot_id",
            "query_hash",
        }:
            raise QueryError("INVALID_CURSOR", "Cursor payload has unexpected structure.")
        if payload["snapshot_id"] != self.snapshot.snapshot_id:
            raise QueryError(
                "SNAPSHOT_MISMATCH",
                "Cursor belongs to a different snapshot; restart pagination without cursor.",
            )
        if payload["query_hash"] != expected_query_hash:
            raise QueryError(
                "CURSOR_QUERY_MISMATCH",
                "Cursor does not match the requested filters; restart pagination without cursor.",
            )
        offset = payload["offset"]
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise QueryError("INVALID_CURSOR", "Cursor offset must be a non-negative integer.")
        if total_matched == 0 or offset >= total_matched:
            raise QueryError("INVALID_CURSOR", "Cursor offset is out of range.")
        return offset

    def _envelope(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot.snapshot_id,
            "registry_snapshot_date": self.registry.snapshot_date,
            "collection_state": self.snapshot.collection_state,
            "snapshot_generated_at": self.snapshot.generated_at,
            "snapshot_stale": self._snapshot_stale(),
        }

    def _health_for(self, rec: PersonRecord) -> dict[str, Any]:
        if rec.rss_url is None:
            return {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "name": rec.name,
                "company": rec.company,
                "rss_url": None,
                "status": "no_feed",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": None,
                "last_success_at": None,
                "http_status": None,
                "consecutive_failures": 0,
                "stale": False,
                "stale_reason": None,
            }
        if rec.source_status == "verified_feed_non_https":
            return {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "name": rec.name,
                "company": rec.company,
                "rss_url": rec.rss_url,
                "status": "skipped_non_https",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": None,
                "last_success_at": None,
                "http_status": None,
                "consecutive_failures": 0,
                "stale": False,
                "stale_reason": None,
            }
        cached = self.snapshot.health_by_source.get(rec.source_id)
        if cached is None:
            return {
                "source_id": rec.source_id,
                "person_id": rec.person_id,
                "name": rec.name,
                "company": rec.company,
                "rss_url": rec.rss_url,
                "status": "not_collected",
                "fetch_policy": rec.fetch_policy,
                "last_checked_at": None,
                "last_success_at": None,
                "http_status": None,
                "consecutive_failures": 0,
                "stale": False,
                "stale_reason": None,
            }
        return {
            "source_id": rec.source_id,
            "person_id": rec.person_id,
            "name": rec.name,
            "company": rec.company,
            "rss_url": rec.rss_url,
            "status": str(cached.get("status", "unknown")),
            "fetch_policy": rec.fetch_policy,
            "last_checked_at": cached.get("last_checked_at"),
            "last_success_at": cached.get("last_success_at"),
            "http_status": cached.get("http_status"),
            "consecutive_failures": int(cached.get("consecutive_failures", 0)),
            "stale": bool(cached.get("stale", False)),
            "stale_reason": cached.get("stale_reason"),
        }

    def list_people(
        self,
        company: str | None = None,
        source_type: str | None = None,
        has_rss: bool | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        _reject_extra(extra)
        limit = _validate_limit(limit)

        norm_company: str | None = None
        if company is not None:
            c = company.strip().lower()
            if c not in ("anthropic", "openai"):
                raise QueryError("INVALID_PARAMETER", "company must be 'Anthropic' or 'OpenAI'.")
            norm_company = "Anthropic" if c == "anthropic" else "OpenAI"

        if source_type is not None and source_type not in ("blog", "professional_newsletter"):
            raise QueryError(
                "INVALID_PARAMETER",
                "source_type must be 'blog' or 'professional_newsletter'.",
            )
        if has_rss is not None and not isinstance(has_rss, bool):
            raise QueryError("INVALID_PARAMETER", "has_rss must be a boolean.")
        norm_query = query.strip().casefold() if isinstance(query, str) and query.strip() else None

        filters = {
            "company": norm_company,
            "source_type": source_type,
            "has_rss": has_rss,
            "query": norm_query,
        }
        qhash = _hash_query("list_people", filters)

        matched: list[PersonRecord] = []
        for rec in self.registry.people:
            if norm_company and rec.company != norm_company:
                continue
            if source_type and rec.source_type != source_type:
                continue
            if has_rss is not None and ((rec.rss_url is not None) != has_rss):
                continue
            if norm_query and norm_query not in rec.name.casefold() and norm_query not in rec.person_id:
                continue
            matched.append(rec)

        offset = self._decode_cursor(cursor, len(matched), qhash) if cursor is not None else 0
        page = matched[offset : offset + limit]
        next_cursor = (
            _encode_cursor(offset + limit, self.snapshot.snapshot_id, qhash)
            if offset + limit < len(matched)
            else None
        )

        out = self._envelope()
        out.update(
            {
                "total_matched": len(matched),
                "limit": limit,
                "items": [
                    {
                        "person_id": r.person_id,
                        "source_id": r.source_id,
                        "name": r.name,
                        "company": r.company,
                        "employment_status": r.employment_status,
                        "source_type": r.source_type,
                        "writing_url": r.writing_url,
                        "rss_url": r.rss_url,
                        "source_status": r.source_status,
                        "employment_evidence_date": r.employment_evidence_date,
                        "checked_on": r.checked_on,
                    }
                    for r in page
                ],
                "next_cursor": next_cursor,
            }
        )
        return out

    def get_person(self, person_id: str, **extra: Any) -> dict[str, Any]:
        _reject_extra(extra)
        if not isinstance(person_id, str) or not person_id.strip():
            raise QueryError("INVALID_PARAMETER", "person_id must be a non-empty string.")
        rec = self.registry.by_person_id.get(person_id.strip())
        if rec is None:
            raise QueryError("NOT_FOUND", f"Unknown person_id: {person_id!r}.")

        health = self._health_for(rec)
        recent_items: list[dict[str, Any]] = []
        if self.snapshot.collection_state == "collected":
            person_updates = [it for it in self.snapshot.items if it.get("person_id") == rec.person_id]
            person_updates.sort(key=self._update_sort_key)
            for it in person_updates[:10]:
                recent_items.append(self._format_update(it, rec, health))

        out = self._envelope()
        out.update(
            {
                "person_id": rec.person_id,
                "source_id": rec.source_id,
                "name": rec.name,
                "company": rec.company,
                "employment_status": rec.employment_status,
                "source_type": rec.source_type,
                "writing_url": rec.writing_url,
                "rss_url": rec.rss_url,
                "source_status": rec.source_status,
                "fetch_policy": rec.fetch_policy,
                "provenance": {
                    "employment_evidence_url": rec.employment_evidence_url,
                    "employment_evidence_date": rec.employment_evidence_date,
                    "writing_evidence_url": rec.writing_evidence_url,
                    "checked_on": rec.checked_on,
                    "registry_snapshot_date": self.registry.snapshot_date,
                },
                "source_health": health,
                "recent_updates": recent_items,
                "content_policy": "metadata_only",
            }
        )
        if self.snapshot.collection_state != "collected":
            out["notice"] = (
                "Feed updates have not been collected yet. Run `frontier-ai-researchers-refresh` "
                "to populate the local metadata cache."
            )
        elif rec.source_status == "verified_feed" and health.get("last_success_at") is None:
            out["notice"] = (
                f"This feed has not had a successful refresh yet (status={health['status']}). "
                "Empty recent_updates does NOT mean no posts exist."
            )
        return out

    @staticmethod
    def _update_sort_key(item: dict[str, Any]) -> tuple[int, float, float, str]:
        pub = item.get("published_at")
        fetched = item.get("fetched_at") or ""
        pub_ts = parse_utc(pub).timestamp() if isinstance(pub, str) else 0.0
        fetched_ts = parse_utc(fetched).timestamp() if fetched else 0.0
        return (
            0 if pub is not None else 1,
            -pub_ts,
            -fetched_ts,
            str(item.get("item_id", "")),
        )

    @staticmethod
    def _format_update(
        item: dict[str, Any],
        rec: PersonRecord,
        health: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "item_id": item["item_id"],
            "source_id": item["source_id"],
            "person_id": item["person_id"],
            "name": rec.name,
            "company": rec.company,
            "title": item["title"],
            "canonical_url": item["canonical_url"],
            "published_at": item.get("published_at"),
            "published_at_precision": item.get("published_at_precision", "unknown"),
            "updated_at": item.get("updated_at"),
            "fetched_at": item["fetched_at"],
            "first_seen_at": item.get("first_seen_at", item["fetched_at"]),
            "source_status": health["status"],
            "source_stale": health["stale"],
            "source_stale_reason": health["stale_reason"],
            "content_policy": "metadata_only",
        }

    def latest_updates(
        self,
        person_id: str | None = None,
        company: str | None = None,
        source_type: str | None = None,
        days: int | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        _reject_extra(extra)
        limit = _validate_limit(limit)

        if person_id is not None:
            person_id = person_id.strip()
            if person_id not in self.registry.by_person_id:
                raise QueryError("NOT_FOUND", f"Unknown person_id: {person_id!r}.")

        norm_company: str | None = None
        if company is not None:
            c = company.strip().lower()
            if c not in ("anthropic", "openai"):
                raise QueryError("INVALID_PARAMETER", "company must be 'Anthropic' or 'OpenAI'.")
            norm_company = "Anthropic" if c == "anthropic" else "OpenAI"

        if source_type is not None and source_type not in ("blog", "professional_newsletter"):
            raise QueryError(
                "INVALID_PARAMETER",
                "source_type must be 'blog' or 'professional_newsletter'.",
            )

        if days is not None:
            if not isinstance(days, int) or isinstance(days, bool) or days < 1 or days > MAX_DAYS:
                raise QueryError("INVALID_PARAMETER", f"days must be an integer between 1 and {MAX_DAYS}.")

        filters = {
            "person_id": person_id,
            "company": norm_company,
            "source_type": source_type,
            "days": days,
        }
        qhash = _hash_query("latest_updates", filters)

        scope_records = [
            rec
            for rec in self.registry.people
            if (not person_id or rec.person_id == person_id)
            and (not norm_company or rec.company == norm_company)
            and (not source_type or rec.source_type == source_type)
        ]
        coverage = {
            "eligible_feeds": 0,
            "succeeded_feeds": 0,
            "failed_or_denied_feeds": 0,
            "not_collected_feeds": 0,
            "no_feed_people": 0,
            "skipped_non_https_feeds": 0,
        }
        for rec in scope_records:
            h = self._health_for(rec)
            st = h["status"]
            if st == "no_feed":
                coverage["no_feed_people"] += 1
            elif st == "skipped_non_https":
                coverage["skipped_non_https_feeds"] += 1
            else:
                coverage["eligible_feeds"] += 1
                if h.get("last_success_at") is not None:
                    coverage["succeeded_feeds"] += 1
                elif st == "not_collected":
                    coverage["not_collected_feeds"] += 1
                else:
                    coverage["failed_or_denied_feeds"] += 1

        if self.snapshot.collection_state != "collected":
            if cursor is not None:
                self._decode_cursor(cursor, 0, qhash)
            out = self._envelope()
            out.update(
                {
                    "total_matched": 0,
                    "limit": limit,
                    "items": [],
                    "next_cursor": None,
                    "collection_coverage": coverage,
                    "content_policy": "metadata_only",
                    "notice": (
                        "Updates are not collected yet (cache is empty). This does NOT mean no posts exist. "
                        "Run `frontier-ai-researchers-refresh` explicitly to collect metadata from registered HTTPS feeds."
                    ),
                }
            )
            return out

        cutoff = self._now() - dt.timedelta(days=days) if days is not None else None
        matched: list[dict[str, Any]] = []
        for it in self.snapshot.items:
            rec = self.registry.by_person_id.get(str(it.get("person_id", "")))
            if rec is None:
                continue
            if person_id and rec.person_id != person_id:
                continue
            if norm_company and rec.company != norm_company:
                continue
            if source_type and rec.source_type != source_type:
                continue
            if cutoff is not None:
                pub = it.get("published_at")
                if not isinstance(pub, str) or parse_utc(pub) < cutoff:
                    continue
            matched.append(it)

        matched.sort(key=self._update_sort_key)
        offset = self._decode_cursor(cursor, len(matched), qhash) if cursor is not None else 0
        page = matched[offset : offset + limit]
        next_cursor = (
            _encode_cursor(offset + limit, self.snapshot.snapshot_id, qhash)
            if offset + limit < len(matched)
            else None
        )

        formatted = []
        for it in page:
            rec = self.registry.by_person_id[it["person_id"]]
            formatted.append(self._format_update(it, rec, self._health_for(rec)))

        out = self._envelope()
        out.update(
            {
                "total_matched": len(matched),
                "limit": limit,
                "items": formatted,
                "next_cursor": next_cursor,
                "collection_coverage": coverage,
                "content_policy": "metadata_only",
            }
        )
        if coverage["succeeded_feeds"] == 0:
            out["collection_state"] = "no_successful_refresh"
            out["notice"] = (
                "No eligible feed in this scope has had a successful refresh yet. "
                "Empty items do NOT mean no posts exist; check `get_source_health` or run `frontier-ai-researchers-refresh`."
            )
        return out

    def get_source_health(
        self,
        source_id: str | None = None,
        person_id: str | None = None,
        company: str | None = None,
        status: str | None = None,
        stale_only: bool = False,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        _reject_extra(extra)
        limit = _validate_limit(limit)

        if source_id is not None:
            source_id = source_id.strip()
            if source_id not in self.registry.by_source_id:
                raise QueryError("NOT_FOUND", f"Unknown source_id: {source_id!r}.")
        if person_id is not None:
            person_id = person_id.strip()
            if person_id not in self.registry.by_person_id:
                raise QueryError("NOT_FOUND", f"Unknown person_id: {person_id!r}.")

        norm_company: str | None = None
        if company is not None:
            c = company.strip().lower()
            if c not in ("anthropic", "openai"):
                raise QueryError("INVALID_PARAMETER", "company must be 'Anthropic' or 'OpenAI'.")
            norm_company = "Anthropic" if c == "anthropic" else "OpenAI"

        if not isinstance(stale_only, bool):
            raise QueryError("INVALID_PARAMETER", "stale_only must be a boolean.")

        filters = {
            "source_id": source_id,
            "person_id": person_id,
            "company": norm_company,
            "status": status,
            "stale_only": stale_only,
        }
        qhash = _hash_query("get_source_health", filters)

        all_health = [self._health_for(r) for r in self.registry.people]
        summary_by_status: dict[str, int] = {}
        for row in all_health:
            st = row["status"]
            summary_by_status[st] = summary_by_status.get(st, 0) + 1

        matched: list[dict[str, Any]] = []
        for row in all_health:
            if source_id and row["source_id"] != source_id:
                continue
            if person_id and row["person_id"] != person_id:
                continue
            if norm_company and row["company"] != norm_company:
                continue
            if status and row["status"] != status:
                continue
            if stale_only and not row["stale"]:
                continue
            matched.append(row)

        matched.sort(key=lambda r: r["source_id"])
        offset = self._decode_cursor(cursor, len(matched), qhash) if cursor is not None else 0
        page = matched[offset : offset + limit]
        next_cursor = (
            _encode_cursor(offset + limit, self.snapshot.snapshot_id, qhash)
            if offset + limit < len(matched)
            else None
        )

        out = self._envelope()
        out.update(
            {
                "staleness_sla_hours": self.snapshot.staleness_sla_hours,
                "summary_by_status": dict(sorted(summary_by_status.items())),
                "total_matched": len(matched),
                "limit": limit,
                "sources": page,
                "next_cursor": next_cursor,
            }
        )
        return out
