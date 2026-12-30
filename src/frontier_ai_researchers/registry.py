"""Pure stdlib loader for the curated public registry (registry/people.json).

Computes stable, deterministic person/source/item IDs without mutating the
curated registry file or falling back to synthetic fixtures.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ENV_REGISTRY_PATH = "FRONTIER_AI_REGISTRY_PATH"
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def default_registry_path() -> Path:
    """Resolve the real curated registry/people.json path (no synthetic fallback)."""
    env_val = os.environ.get(ENV_REGISTRY_PATH)
    if env_val:
        return Path(env_val).expanduser().resolve()
    repo_candidate = Path(__file__).resolve().parents[2] / "registry" / "people.json"
    if repo_candidate.is_file():
        return repo_candidate
    cwd_candidate = Path.cwd() / "registry" / "people.json"
    if cwd_candidate.is_file():
        return cwd_candidate
    raise FileNotFoundError(
        f"Curated registry not found at {repo_candidate} or {cwd_candidate}. "
        f"Pass --registry or set {ENV_REGISTRY_PATH}."
    )


def slugify_name(name: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = _NON_ALNUM_RE.sub("-", ascii_text.lower()).strip("-")
    if not slug:
        raise ValueError(f"Cannot derive deterministic slug from name: {name!r}")
    return slug


def make_person_id(name: str) -> str:
    return f"p_{slugify_name(name)}"


def make_source_id(name: str, rss_url: str | None, writing_url: str) -> str:
    slug = slugify_name(name)
    key = (rss_url or writing_url).strip()
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    return f"s_{slug}_{digest}"


def make_item_id(source_id: str, canonical_url: str) -> str:
    digest = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:12]
    return f"i_{source_id}_{digest}"


@dataclass(frozen=True)
class PersonRecord:
    person_id: str
    source_id: str
    name: str
    company: str
    employment_status: str
    source_type: str
    writing_url: str
    rss_url: str | None
    source_status: str
    fetch_policy: str
    employment_evidence_url: str
    employment_evidence_date: str
    writing_evidence_url: str
    checked_on: str


@dataclass(frozen=True)
class Registry:
    path: Path
    snapshot_date: str
    scope: str
    registry_digest: str
    counts: dict[str, Any]
    provenance: list[dict[str, Any]]
    people: tuple[PersonRecord, ...]
    by_person_id: dict[str, PersonRecord]
    by_source_id: dict[str, PersonRecord]


def _classify_source(rss_url: str | None) -> tuple[str, str]:
    if rss_url is None:
        return "blog_no_feed", "disabled"
    scheme = urlsplit(rss_url).scheme.lower()
    if scheme == "https":
        return "verified_feed", "rss_conditional_get"
    return "verified_feed_non_https", "disabled"


def load_registry(path: Path | None = None) -> Registry:
    reg_path = (path or default_registry_path()).expanduser().resolve()
    if not reg_path.is_file():
        raise FileNotFoundError(f"Curated registry file not found: {reg_path}")

    raw_bytes = reg_path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()[:12]
    data = json.loads(raw_bytes.decode("utf-8"))

    if not isinstance(data, dict) or "people" not in data or "snapshot_date" not in data:
        raise ValueError(f"Invalid registry format in {reg_path}")

    records: list[PersonRecord] = []
    by_person_id: dict[str, PersonRecord] = {}
    by_source_id: dict[str, PersonRecord] = {}

    for row in data["people"]:
        name = str(row["name"])
        rss_url = row.get("rss_url")
        writing_url = str(row["writing_url"])
        person_id = make_person_id(name)
        source_id = make_source_id(name, rss_url, writing_url)
        if person_id in by_person_id:
            raise ValueError(f"Duplicate derived person_id: {person_id}")
        if source_id in by_source_id:
            raise ValueError(f"Duplicate derived source_id: {source_id}")

        source_status, fetch_policy = _classify_source(rss_url)
        rec = PersonRecord(
            person_id=person_id,
            source_id=source_id,
            name=name,
            company=str(row["company"]),
            employment_status=str(row["employment_status"]),
            source_type=str(row["source_type"]),
            writing_url=writing_url,
            rss_url=str(rss_url) if rss_url is not None else None,
            source_status=source_status,
            fetch_policy=fetch_policy,
            employment_evidence_url=str(row["employment_evidence_url"]),
            employment_evidence_date=str(row["employment_evidence_date"]),
            writing_evidence_url=str(row["writing_evidence_url"]),
            checked_on=str(row["checked_on"]),
        )
        records.append(rec)
        by_person_id[person_id] = rec
        by_source_id[source_id] = rec

    records.sort(key=lambda r: (r.company, r.name.casefold(), r.person_id))

    return Registry(
        path=reg_path,
        snapshot_date=str(data["snapshot_date"]),
        scope=str(data.get("scope", "")),
        registry_digest=digest,
        counts=dict(data.get("counts", {})),
        provenance=list(data.get("provenance", [])),
        people=tuple(records),
        by_person_id=by_person_id,
        by_source_id=by_source_id,
    )
