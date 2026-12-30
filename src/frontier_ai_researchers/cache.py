"""Local versioned snapshot cache (pure stdlib, zero network access).

Snapshots are written by the separate `frontier-ai-researchers-refresh` CLI and
read strictly offline by the MCP server. Every load checks:
- manifest registry_digest binding against the active curated registry
- symlink rejection and bounded file read caps
- SHA-256 checksum & byte-size integrity
- strict metadata-only schema, type, timestamp, URL, and deterministic ID validation
Snapshots are immutable; temp dirs use PID + UUID and existing target dirs are never deleted.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .feed_parser import MAX_TITLE_LEN, MAX_URL_LEN, canonicalize_item_url
from .registry import Registry, make_item_id

ENV_CACHE_DIR = "FRONTIER_AI_CACHE_DIR"
DEFAULT_STALENESS_SLA_HOURS = 24
SNAPSHOT_FILES = ("latest_updates.json", "source_health.json")
MAX_MANIFEST_BYTES = 1 * 1024 * 1024
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024

_EXACT_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RAW_HTML_TAG_RE = re.compile(r"<\s*/?\s*(?:script|div|p|html|body|iframe|style)\b", re.IGNORECASE)
_ITEM_KEYS = frozenset(
    {
        "item_id",
        "source_id",
        "person_id",
        "title",
        "canonical_url",
        "published_at",
        "published_at_precision",
        "updated_at",
        "fetched_at",
        "first_seen_at",
        "content_policy",
    }
)
_HEALTH_KEYS = frozenset(
    {
        "source_id",
        "person_id",
        "status",
        "fetch_policy",
        "last_checked_at",
        "last_success_at",
        "http_status",
        "etag",
        "last_modified",
        "consecutive_failures",
        "stale",
        "stale_reason",
    }
)
_VALID_HEALTH_STATUSES = frozenset(
    {
        "healthy",
        "not_modified",
        "access_denied",
        "robots_disallowed",
        "failed",
        "stale",
        "not_collected",
        "no_feed",
        "skipped_non_https",
    }
)
_VALID_FETCH_POLICIES = frozenset({"rss_conditional_get", "disabled"})


class CacheError(RuntimeError):
    """Raised when a local snapshot cache exists but fails integrity or schema checks."""


def default_cache_dir() -> Path:
    env_val = os.environ.get(ENV_CACHE_DIR)
    if env_val:
        return Path(env_val).expanduser().resolve()
    return (Path.home() / ".cache" / "frontier-ai-researchers").resolve()


@dataclass(frozen=True)
class LoadedSnapshot:
    snapshot_id: str
    collection_state: str  # "not_collected" | "collected"
    generated_at: str | None
    staleness_sla_hours: int
    items: tuple[dict[str, Any], ...]
    health_by_source: dict[str, dict[str, Any]]
    manifest: dict[str, Any] | None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_file(path: Path) -> None:
    with path.open("rb") as fh:
        os.fsync(fh.fileno())


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _is_non_bool_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_valid_exact_utc(val: Any) -> bool:
    if not isinstance(val, str) or not _EXACT_UTC_RE.match(val):
        return False
    try:
        dt.datetime.fromisoformat(val[:-1] + "+00:00")
        return True
    except ValueError:
        return False


def _is_valid_date_only(val: Any) -> bool:
    if not isinstance(val, str) or not _DATE_ONLY_RE.match(val):
        return False
    try:
        dt.date.fromisoformat(val)
        return True
    except ValueError:
        return False


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _safe_snapshot_dir(snapshots_root: Path, snapshot_id: str) -> Path:
    if not snapshot_id or "/" in snapshot_id or "\\" in snapshot_id or ".." in snapshot_id:
        raise CacheError(f"Unsafe snapshot_id in cache pointer: {snapshot_id!r}")
    if snapshots_root.is_symlink():
        raise CacheError("Snapshots root must not be a symlink.")
    root_resolved = snapshots_root.resolve()
    raw_candidate = root_resolved / snapshot_id
    if raw_candidate.is_symlink():
        raise CacheError(f"Snapshot directory must not be a symlink: {snapshot_id!r}")
    candidate = raw_candidate.resolve()
    if candidate.parent != root_resolved:
        raise CacheError(f"Snapshot path escapes cache directory: {snapshot_id!r}")
    return candidate


def _read_regular_bounded(path: Path, expected_parent: Path, max_bytes: int, label: str) -> bytes:
    if path.is_symlink():
        raise CacheError(f"{label} must not be a symlink.")
    if not path.is_file():
        raise CacheError(f"{label} is missing.")
    resolved = path.resolve()
    if resolved.parent != expected_parent.resolve():
        raise CacheError(f"{label} escapes its snapshot directory.")
    size = resolved.stat().st_size
    if size > max_bytes:
        raise CacheError(f"{label} exceeds maximum size of {max_bytes} bytes.")
    with resolved.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise CacheError(f"{label} exceeds maximum size of {max_bytes} bytes.")
    return data


def _validate_items(items: Any, registry: Registry) -> tuple[dict[str, Any], ...]:
    if not isinstance(items, list):
        raise CacheError("latest_updates.json must be a JSON array.")
    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            raise CacheError(f"latest_updates[{idx}] must be an object.")
        if set(it.keys()) != _ITEM_KEYS:
            raise CacheError(f"latest_updates[{idx}] has unexpected or missing keys.")
        if it["content_policy"] != "metadata_only":
            raise CacheError(f"latest_updates[{idx}] violates metadata_only policy.")

        sid = it["source_id"]
        pid = it["person_id"]
        if not isinstance(sid, str) or sid not in registry.by_source_id:
            raise CacheError(f"latest_updates[{idx}] references unknown source_id.")
        rec = registry.by_source_id[sid]
        if pid != rec.person_id:
            raise CacheError(f"latest_updates[{idx}] person_id does not match source_id.")

        title = it["title"]
        if (
            not isinstance(title, str)
            or not title.strip()
            or len(title) > MAX_TITLE_LEN
            or _has_control_chars(title)
            or _RAW_HTML_TAG_RE.search(title)
        ):
            raise CacheError(f"latest_updates[{idx}] has invalid title.")

        url = it["canonical_url"]
        if not isinstance(url, str) or len(url) > MAX_URL_LEN:
            raise CacheError(f"latest_updates[{idx}] has invalid canonical_url.")
        canon = canonicalize_item_url(url, url)
        if canon is None or canon != url:
            raise CacheError(f"latest_updates[{idx}] canonical_url failed safety/canonicalization check.")

        expected_iid = make_item_id(sid, url)
        if it["item_id"] != expected_iid:
            raise CacheError(f"latest_updates[{idx}] item_id does not match deterministic provenance ID.")
        if expected_iid in seen_ids:
            raise CacheError(f"latest_updates[{idx}] duplicate item_id.")
        seen_ids.add(expected_iid)

        precision = it["published_at_precision"]
        pub = it["published_at"]
        if precision == "unknown":
            if pub is not None:
                raise CacheError(f"latest_updates[{idx}] unknown precision requires null published_at.")
        elif precision == "date_only":
            if not _is_valid_date_only(pub):
                raise CacheError(f"latest_updates[{idx}] invalid date_only published_at.")
        elif precision == "exact":
            if not _is_valid_exact_utc(pub):
                raise CacheError(f"latest_updates[{idx}] invalid exact published_at.")
        else:
            raise CacheError(f"latest_updates[{idx}] invalid published_at_precision.")

        upd = it["updated_at"]
        if upd is not None and not (_is_valid_exact_utc(upd) or _is_valid_date_only(upd)):
            raise CacheError(f"latest_updates[{idx}] invalid updated_at.")
        if not _is_valid_exact_utc(it["fetched_at"]) or not _is_valid_exact_utc(it["first_seen_at"]):
            raise CacheError(f"latest_updates[{idx}] invalid fetched_at or first_seen_at.")

        validated.append(it)
    return tuple(validated)


def _validate_health(rows: Any, registry: Registry) -> dict[str, dict[str, Any]]:
    if not isinstance(rows, list):
        raise CacheError("source_health.json must be a JSON array.")
    health_by_source: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            raise CacheError(f"source_health[{idx}] must be an object.")
        if set(row.keys()) != _HEALTH_KEYS:
            raise CacheError(f"source_health[{idx}] has unexpected or missing keys.")

        sid = row["source_id"]
        if not isinstance(sid, str) or sid not in registry.by_source_id:
            raise CacheError(f"source_health[{idx}] references unknown source_id.")
        if sid in health_by_source:
            raise CacheError(f"source_health[{idx}] duplicate source_id.")
        rec = registry.by_source_id[sid]
        if row["person_id"] != rec.person_id:
            raise CacheError(f"source_health[{idx}] person_id does not match source_id.")
        if row["status"] not in _VALID_HEALTH_STATUSES:
            raise CacheError(f"source_health[{idx}] invalid status.")
        if row["fetch_policy"] not in _VALID_FETCH_POLICIES:
            raise CacheError(f"source_health[{idx}] invalid fetch_policy.")

        for ts_field in ("last_checked_at", "last_success_at"):
            val = row[ts_field]
            if val is not None and not _is_valid_exact_utc(val):
                raise CacheError(f"source_health[{idx}] invalid {ts_field}.")

        http_status = row["http_status"]
        if http_status is not None and (not _is_non_bool_int(http_status) or not 100 <= http_status <= 599):
            raise CacheError(f"source_health[{idx}] invalid http_status.")
        for str_field in ("etag", "last_modified", "stale_reason"):
            val = row[str_field]
            if val is not None and (not isinstance(val, str) or len(val) > 256):
                raise CacheError(f"source_health[{idx}] invalid {str_field}.")
        if not _is_non_bool_int(row["consecutive_failures"]) or row["consecutive_failures"] < 0:
            raise CacheError(f"source_health[{idx}] invalid consecutive_failures.")
        if not isinstance(row["stale"], bool):
            raise CacheError(f"source_health[{idx}] invalid stale flag.")

        health_by_source[sid] = row
    return health_by_source


def load_snapshot(cache_dir: Path, registry: Registry) -> LoadedSnapshot:
    """Load and strictly validate the active local snapshot, or return `not_collected`."""
    base = cache_dir.expanduser().resolve()
    pointer_path = base / "current.json"
    if not pointer_path.exists() and not pointer_path.is_symlink():
        return LoadedSnapshot(
            snapshot_id=f"registry_only_{registry.registry_digest}",
            collection_state="not_collected",
            generated_at=None,
            staleness_sla_hours=DEFAULT_STALENESS_SLA_HOURS,
            items=(),
            health_by_source={},
            manifest=None,
        )

    try:
        pointer_raw = _read_regular_bounded(pointer_path, base, MAX_MANIFEST_BYTES, "current.json")
        pointer = json.loads(pointer_raw.decode("utf-8"))
        snapshot_id = pointer["snapshot_id"]
        if not isinstance(snapshot_id, str):
            raise ValueError("snapshot_id must be a string")
    except CacheError:
        raise
    except Exception as exc:
        raise CacheError(f"Malformed cache pointer {pointer_path}: {exc}") from exc

    snap_dir = _safe_snapshot_dir(base / "snapshots", snapshot_id)
    manifest_raw = _read_regular_bounded(
        snap_dir / "manifest.json", snap_dir, MAX_MANIFEST_BYTES, "manifest.json"
    )
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except Exception as exc:
        raise CacheError(f"Malformed manifest.json for {snapshot_id}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise CacheError(f"manifest.json for {snapshot_id} must be an object.")
    if manifest.get("snapshot_id") != snapshot_id:
        raise CacheError(f"Manifest snapshot_id mismatch for {snapshot_id}")
    if manifest.get("registry_digest") != registry.registry_digest:
        raise CacheError(
            "Snapshot registry_digest does not match active registry/people.json; "
            "run frontier-ai-researchers-refresh to rebuild cache."
        )
    if not _is_valid_exact_utc(manifest.get("generated_at")):
        raise CacheError(f"Invalid manifest generated_at for {snapshot_id}")
    sla = manifest.get("staleness_sla_hours", DEFAULT_STALENESS_SLA_HOURS)
    if not _is_non_bool_int(sla) or not 1 <= sla <= 720:
        raise CacheError(f"Invalid manifest staleness_sla_hours for {snapshot_id}")

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        raise CacheError(f"Manifest artifacts missing or invalid for {snapshot_id}")

    payloads: dict[str, Any] = {}
    for fname in SNAPSHOT_FILES:
        meta = artifacts.get(fname)
        if not isinstance(meta, dict):
            raise CacheError(f"Manifest missing checksum entry for {fname}")
        raw = _read_regular_bounded(snap_dir / fname, snap_dir, MAX_ARTIFACT_BYTES, fname)
        if len(raw) != meta.get("bytes") or _sha256_bytes(raw) != meta.get("sha256"):
            raise CacheError(f"Integrity check failed for snapshot artifact {fname}")
        try:
            payloads[fname] = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise CacheError(f"Malformed JSON in snapshot artifact {fname}: {exc}") from exc

    items = _validate_items(payloads["latest_updates.json"], registry)
    health_by_source = _validate_health(payloads["source_health.json"], registry)

    return LoadedSnapshot(
        snapshot_id=snapshot_id,
        collection_state="collected",
        generated_at=str(manifest["generated_at"]),
        staleness_sla_hours=int(sla),
        items=items,
        health_by_source=health_by_source,
        manifest=manifest,
    )


def write_snapshot_atomic(
    cache_dir: Path,
    snapshot_id: str,
    generated_at: str,
    registry_digest: str,
    items: list[dict[str, Any]],
    health_rows: list[dict[str, Any]],
    staleness_sla_hours: int = DEFAULT_STALENESS_SLA_HOURS,
    collector_version: str = "0.1.0",
) -> dict[str, Any]:
    """Write an immutable checksummed snapshot and atomically swap `current.json`."""
    base = cache_dir.expanduser().resolve()
    snapshots_root = base / "snapshots"
    snapshots_root.mkdir(parents=True, exist_ok=True)
    target_dir = _safe_snapshot_dir(snapshots_root, snapshot_id)
    if target_dir.exists():
        raise CacheError(f"Immutable snapshot already exists: {snapshot_id}")

    nonce = uuid.uuid4().hex[:8]
    tmp_dir = snapshots_root / f".tmp_{snapshot_id}_{os.getpid()}_{nonce}"
    tmp_dir.mkdir(parents=True, exist_ok=False)

    try:
        artifacts: dict[str, dict[str, Any]] = {}
        file_contents = {
            "latest_updates.json": items,
            "source_health.json": health_rows,
        }
        for fname, obj in file_contents.items():
            raw = (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            fpath = tmp_dir / fname
            fpath.write_bytes(raw)
            _fsync_file(fpath)
            artifacts[fname] = {
                "sha256": _sha256_bytes(raw),
                "bytes": len(raw),
            }

        manifest = {
            "schema_version": "0.1.0",
            "snapshot_id": snapshot_id,
            "generated_at": generated_at,
            "registry_digest": registry_digest,
            "collector_version": collector_version,
            "staleness_sla_hours": staleness_sla_hours,
            "counts": {
                "items_total": len(items),
                "sources_total": len(health_rows),
                "healthy_or_not_modified": sum(
                    1 for r in health_rows if r.get("status") in ("healthy", "not_modified")
                ),
                "stale_sources": sum(1 for r in health_rows if r.get("stale")),
            },
            "artifacts": artifacts,
        }
        manifest_raw = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        manifest_path = tmp_dir / "manifest.json"
        manifest_path.write_bytes(manifest_raw)
        _fsync_file(manifest_path)

        if target_dir.exists():
            raise CacheError(f"Immutable snapshot already exists: {snapshot_id}")
        os.replace(tmp_dir, target_dir)
        _fsync_dir(snapshots_root)

        pointer_tmp = base / f".current.json.tmp.{os.getpid()}.{nonce}"
        pointer_raw = (
            json.dumps({"snapshot_id": snapshot_id, "generated_at": generated_at}, indent=2) + "\n"
        ).encode("utf-8")
        pointer_tmp.write_bytes(pointer_raw)
        _fsync_file(pointer_tmp)
        os.replace(pointer_tmp, base / "current.json")
        _fsync_dir(base)
        return manifest
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
