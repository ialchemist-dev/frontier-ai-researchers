"""Offline unit tests for real registry/people.json loading, cache validation, and QueryEngine."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest

from frontier_ai_researchers.cache import CacheError, load_snapshot, write_snapshot_atomic
from frontier_ai_researchers.query import QueryEngine, QueryError
from frontier_ai_researchers.registry import load_registry, make_item_id

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO_ROOT / "registry" / "people.json"


def _make_engine(tmp_path: Path, now_utc: dt.datetime | None = None) -> QueryEngine:
    reg = load_registry(REGISTRY_PATH)
    snap = load_snapshot(tmp_path, reg)
    return QueryEngine(registry=reg, snapshot=snap, now_utc=now_utc)


def _valid_pair(reg):
    feed_people = [p for p in reg.people if p.source_status == "verified_feed"]
    p1, p2 = feed_people[0], feed_people[1]
    items = [
        {
            "item_id": make_item_id(p1.source_id, "https://example.org/recent"),
            "source_id": p1.source_id,
            "person_id": p1.person_id,
            "title": "Recent dated item",
            "canonical_url": "https://example.org/recent",
            "published_at": "2026-12-28T10:00:00Z",
            "published_at_precision": "exact",
            "updated_at": None,
            "fetched_at": "2026-12-30T12:00:00Z",
            "first_seen_at": "2026-12-29T00:00:00Z",
            "content_policy": "metadata_only",
        },
        {
            "item_id": make_item_id(p2.source_id, "https://example.org/undated"),
            "source_id": p2.source_id,
            "person_id": p2.person_id,
            "title": "Undated evergreen item",
            "canonical_url": "https://example.org/undated",
            "published_at": None,
            "published_at_precision": "unknown",
            "updated_at": None,
            "fetched_at": "2026-12-30T12:00:00Z",
            "first_seen_at": "2026-12-30T12:00:00Z",
            "content_policy": "metadata_only",
        },
    ]
    health = [
        {
            "source_id": p1.source_id,
            "person_id": p1.person_id,
            "status": "healthy",
            "fetch_policy": p1.fetch_policy,
            "last_checked_at": "2026-12-30T12:00:00Z",
            "last_success_at": "2026-12-30T12:00:00Z",
            "http_status": 200,
            "etag": None,
            "last_modified": None,
            "consecutive_failures": 0,
            "stale": False,
            "stale_reason": None,
        },
        {
            "source_id": p2.source_id,
            "person_id": p2.person_id,
            "status": "access_denied",
            "fetch_policy": p2.fetch_policy,
            "last_checked_at": "2026-12-30T12:00:00Z",
            "last_success_at": "2026-12-29T00:00:00Z",
            "http_status": 403,
            "etag": None,
            "last_modified": None,
            "consecutive_failures": 1,
            "stale": True,
            "stale_reason": "access_denied",
        },
    ]
    return p1, p2, items, health


def _rewrite_with_valid_checksum(snap_dir: Path, fname: str, payload) -> None:
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    (snap_dir / fname).write_bytes(raw)
    manifest = json.loads((snap_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["artifacts"][fname] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    (snap_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def test_real_registry_counts_and_deterministic_ids():
    reg = load_registry(REGISTRY_PATH)
    assert reg.snapshot_date == "2026-12-24"
    assert len(reg.people) == 142
    assert sum(1 for p in reg.people if p.company == "Anthropic") == 88
    assert sum(1 for p in reg.people if p.company == "OpenAI") == 54
    assert sum(1 for p in reg.people if p.rss_url is not None) == 95
    assert sum(1 for p in reg.people if p.source_status == "verified_feed") == 94
    assert sum(1 for p in reg.people if p.source_status == "verified_feed_non_https") == 1
    assert sum(1 for p in reg.people if p.source_status == "blog_no_feed") == 47

    reg2 = load_registry(REGISTRY_PATH)
    assert [p.person_id for p in reg.people] == [p.person_id for p in reg2.people]
    assert [p.source_id for p in reg.people] == [p.source_id for p in reg2.people]


def test_uncollected_state_explicitly_not_collected(tmp_path: Path):
    engine = _make_engine(tmp_path)

    updates = engine.latest_updates()
    assert updates["collection_state"] == "not_collected"
    assert updates["snapshot_generated_at"] is None
    assert updates["snapshot_stale"] is None
    assert updates["registry_snapshot_date"] == "2026-12-24"
    assert updates["items"] == []
    assert "does NOT mean no posts exist" in updates["notice"]

    # Even offset=0 cursor MUST be rejected for empty result set.
    from frontier_ai_researchers.query import _encode_cursor, _hash_query
    empty_qhash = _hash_query(
        "latest_updates",
        {"person_id": None, "company": None, "source_type": None, "days": None},
    )
    zero_cur = _encode_cursor(0, engine.snapshot.snapshot_id, empty_qhash)
    with pytest.raises(QueryError) as exc:
        engine.latest_updates(cursor=zero_cur)
    assert exc.value.code == "INVALID_CURSOR"

    health = engine.get_source_health(limit=100)
    assert health["total_matched"] == 142
    assert health["summary_by_status"] == {
        "no_feed": 47,
        "not_collected": 94,
        "skipped_non_https": 1,
    }


def test_list_people_and_health_cursor_binding(tmp_path: Path):
    engine = _make_engine(tmp_path)

    page1 = engine.list_people(company="Anthropic", has_rss=True, limit=10)
    assert page1["total_matched"] == 61
    assert len(page1["items"]) == 10
    assert page1["next_cursor"] is not None

    page2 = engine.list_people(
        company="Anthropic", has_rss=True, limit=10, cursor=page1["next_cursor"]
    )
    assert len(page2["items"]) == 10
    assert {r["person_id"] for r in page1["items"]}.isdisjoint(
        {r["person_id"] for r in page2["items"]}
    )

    with pytest.raises(QueryError) as exc:
        engine.list_people(company="OpenAI", has_rss=True, limit=10, cursor=page1["next_cursor"])
    assert exc.value.code == "CURSOR_QUERY_MISMATCH"

    with pytest.raises(QueryError) as exc:
        engine.list_people(company="Anthropic", has_rss=True, cursor="not-valid-base64!!!")
    assert exc.value.code == "INVALID_CURSOR"

    qhash = json.loads(
        base64.urlsafe_b64decode(page1["next_cursor"] + "=" * (-len(page1["next_cursor"]) % 4))
    )["query_hash"]
    for bad_payload, expected_code in [
        ({"offset": 0, "snapshot_id": "other_snap", "query_hash": qhash}, "SNAPSHOT_MISMATCH"),
        ({"offset": -1, "snapshot_id": engine.snapshot.snapshot_id, "query_hash": qhash}, "INVALID_CURSOR"),
        ({"offset": 999, "snapshot_id": engine.snapshot.snapshot_id, "query_hash": qhash}, "INVALID_CURSOR"),
    ]:
        tok = base64.urlsafe_b64encode(json.dumps(bad_payload).encode()).decode().rstrip("=")
        with pytest.raises(QueryError) as exc:
            engine.list_people(company="Anthropic", has_rss=True, cursor=tok)
        assert exc.value.code == expected_code

    sh_p1 = engine.get_source_health(company="Anthropic", limit=10)
    assert sh_p1["next_cursor"] is not None
    with pytest.raises(QueryError) as exc:
        engine.get_source_health(company="OpenAI", limit=10, cursor=sh_p1["next_cursor"])
    assert exc.value.code == "CURSOR_QUERY_MISMATCH"


def test_limits_and_arbitrary_url_rejection(tmp_path: Path):
    engine = _make_engine(tmp_path)
    for bad_limit in (0, -5, 101, True):
        for fn in (engine.list_people, engine.latest_updates, engine.get_source_health):
            with pytest.raises(QueryError) as exc:
                fn(limit=bad_limit)
            assert exc.value.code == "INVALID_LIMIT"

    with pytest.raises(QueryError) as exc:
        engine.latest_updates(url="https://unregistered.example/feed.xml")
    assert exc.value.code == "UNSUPPORTED_PARAMETER"

    with pytest.raises(QueryError) as exc:
        engine.get_person("p_does-not-exist")
    assert exc.value.code == "NOT_FOUND"


def test_collected_snapshot_dates_and_strict_cache_validation(tmp_path: Path):
    reg = load_registry(REGISTRY_PATH)
    p1, p2, items, health = _valid_pair(reg)

    write_snapshot_atomic(
        cache_dir=tmp_path,
        snapshot_id="snap_20261230T120000_000001Z_test01",
        generated_at="2026-12-30T12:00:00Z",
        registry_digest=reg.registry_digest,
        items=items,
        health_rows=health,
    )

    # Immutable snapshot_id MUST refuse overwrite.
    with pytest.raises(CacheError):
        write_snapshot_atomic(
            cache_dir=tmp_path,
            snapshot_id="snap_20261230T120000_000001Z_test01",
            generated_at="2026-12-30T12:00:00Z",
            registry_digest=reg.registry_digest,
            items=items,
            health_rows=health,
        )

    now = dt.datetime(2026, 12, 30, 15, 0, tzinfo=dt.timezone.utc)
    engine = _make_engine(tmp_path, now_utc=now)
    all_updates = engine.latest_updates(limit=1)
    assert all_updates["collection_state"] == "collected"
    assert all_updates["snapshot_stale"] is False
    assert all_updates["total_matched"] == 2
    assert all_updates["next_cursor"] is not None

    # Cursor bound to query_hash on latest_updates too.
    with pytest.raises(QueryError) as exc:
        engine.latest_updates(company="OpenAI", limit=1, cursor=all_updates["next_cursor"])
    assert exc.value.code == "CURSOR_QUERY_MISMATCH"

    window = engine.latest_updates(days=7)
    assert window["total_matched"] == 1
    assert window["items"][0]["person_id"] == p1.person_id

    late_engine = _make_engine(tmp_path, now_utc=now + dt.timedelta(hours=30))
    assert late_engine.latest_updates()["snapshot_stale"] is True

    snap_dir = tmp_path / "snapshots" / "snap_20261230T120000_000001Z_test01"

    # 1) Mismatched registry_digest rejected even with valid checksums.
    bad_digest_dir = tmp_path / "case_digest"
    write_snapshot_atomic(
        cache_dir=bad_digest_dir,
        snapshot_id="snap_bad_digest",
        generated_at="2026-12-30T12:00:00Z",
        registry_digest="000000000000",
        items=items,
        health_rows=health,
    )
    with pytest.raises(CacheError, match="registry_digest"):
        load_snapshot(bad_digest_dir, reg)

    # 2) Extra body/HTML field rejected even with valid SHA-256 checksum!
    extra_field_items = [dict(items[0], body_html="<html>leaked</html>")]
    _rewrite_with_valid_checksum(snap_dir, "latest_updates.json", extra_field_items)
    with pytest.raises(CacheError, match="unexpected or missing keys"):
        load_snapshot(tmp_path, reg)

    # 3) Mismatched deterministic item_id rejected even with valid checksum!
    bad_id_items = [dict(items[0], item_id="i_forged_id")]
    _rewrite_with_valid_checksum(snap_dir, "latest_updates.json", bad_id_items)
    with pytest.raises(CacheError, match="item_id"):
        load_snapshot(tmp_path, reg)

    # 4) Mismatched checksum rejected.
    (snap_dir / "latest_updates.json").write_text("[]\n", encoding="utf-8")
    with pytest.raises(CacheError, match="Integrity"):
        load_snapshot(tmp_path, reg)

    # 5) Symlink artifact rejected.
    sym_dir = tmp_path / "case_sym"
    write_snapshot_atomic(
        cache_dir=sym_dir,
        snapshot_id="snap_sym",
        generated_at="2026-12-30T12:00:00Z",
        registry_digest=reg.registry_digest,
        items=items,
        health_rows=health,
    )
    real_file = sym_dir / "snapshots" / "snap_sym" / "latest_updates.json"
    backup = sym_dir / "real_updates.json"
    real_file.rename(backup)
    real_file.symlink_to(backup)
    with pytest.raises(CacheError, match="symlink"):
        load_snapshot(sym_dir, reg)


def test_failed_only_snapshot_reports_no_successful_refresh_not_no_posts(tmp_path: Path):
    reg = load_registry(REGISTRY_PATH)
    feeds = [p for p in reg.people if p.source_status == "verified_feed"][:3]
    failed_health = [
        {
            "source_id": p.source_id,
            "person_id": p.person_id,
            "status": "failed",
            "fetch_policy": p.fetch_policy,
            "last_checked_at": "2026-12-30T16:40:00Z",
            "last_success_at": None,
            "http_status": None,
            "etag": None,
            "last_modified": None,
            "consecutive_failures": 1,
            "stale": True,
            "stale_reason": "robots_unavailable",
        }
        for p in feeds
    ]
    write_snapshot_atomic(
        cache_dir=tmp_path,
        snapshot_id="snap_20261230T164000_000001Z_fail03",
        generated_at="2026-12-30T16:40:00Z",
        registry_digest=reg.registry_digest,
        items=[],
        health_rows=failed_health,
    )
    engine = _make_engine(tmp_path, now_utc=dt.datetime(2026, 12, 30, 17, 0, tzinfo=dt.timezone.utc))
    lu = engine.latest_updates()
    assert lu["collection_state"] == "no_successful_refresh"
    assert lu["items"] == []
    assert "do NOT mean no posts exist" in lu["notice"]
    assert lu["collection_coverage"] == {
        "eligible_feeds": 94,
        "succeeded_feeds": 0,
        "failed_or_denied_feeds": 3,
        "not_collected_feeds": 91,
        "no_feed_people": 47,
        "skipped_non_https_feeds": 1,
    }

    gp = engine.get_person(feeds[0].person_id)
    assert "has not had a successful refresh yet" in gp["notice"]

