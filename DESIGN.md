# Technical Design — `frontier-ai-researchers`

**Version:** `0.1.0` | **Date:** `2026-12-30` | **Status:** Phase 1 local read-only `stdio` MCP (`mcp==2.4.1`) & hardened refresh CLI implemented offline; live smoke & push pending review

---

## 1. Architecture Overview

`frontier-ai-researchers` separates **human-curated registry metadata** from **scheduled snapshot collection** and **read-only MCP serving**. Neither contributors nor MCP users depend on an owner's running Mac.

```mermaid
flowchart LR
    PR["Human PRs: registry/people/*.yaml\n+ registry/opt_outs.yaml"] --> VAL["Deterministic Validator\n& Privacy/Hygiene Lint"]
    VAL --> BUILD["Registry Builder\n(people.json, CSV, OPML)"]
    BUILD --> COLLECT["GitHub Actions Cron (6-12h)\nBounded Conditional-GET Collector"]
    COLLECT --> SNAP["Immutable Versioned Snapshot\n(JSON, CSV, OPML, SQLite, manifest.json)"]
    SNAP --> MCP["Thin Read-Only MCP Server\n(stdio first; optional Streamable HTTP)"]
    USER["Any AI Client / Reader"] --> MCP
    USER --> SNAP
```

### Planned Repository Layout (v0.1+)

```text
frontier-ai-researchers/
├── registry/                    # Human PR-editable source of truth (v0.1; empty in Phase 0)
│   ├── people/<person_id>.yaml  # One file per person (minimal merge conflicts)
│   ├── orgs.yaml                # Canonical org_id definitions (anthropic, openai, ...)
│   └── opt_outs.yaml            # Permanent takedown/opt-out suppression ledger
├── schemas/                     # JSON Schema Draft 2020-12 contracts (Phase 0 complete)
├── examples/                    # Synthetic .example fixtures & MCP I/O (Phase 0 complete)
├── scripts/                     # Offline validator (Phase 0); importer/builder/collector (Phase 1-2)
├── src/frontier_ai_researchers/ # Pure stdlib query engine, cache, parser, refresh CLI, thin MCP adapter (Phase 1)
├── docs/                        # Proposal and release notes
├── DESIGN.md
├── POLICIES.md
├── ROADMAP.md
└── README.md
```

---

## 2. Scope, Taxonomy & Explicit States

### 2.1 Affiliation Status (`affiliations[].status`)
A person may hold multiple affiliation records (e.g., `confirmed_current` at one lab and `alumni` at another):
- `confirmed_current`: Live self-attested bio verified at `evidence_checked_at`, or current-year official attribution paired with a departure check.
- `alumni`: Confirmed former member with documented departure or transition evidence.
- `uncertain`: Stale (>180 days since `evidence_checked_at`), ambiguous fellowship/contractor status, or conflicting public claims.

### 2.2 Role Track (`role_track`)
Separates core technical researchers from broader organizational staff so MCP clients can filter cleanly without discarding non-research practitioners:
- `technical_researcher` — Core research, alignment/safety, interpretability, pretraining/scaling, science, red-team research.
- `research_engineer_infra` — Systems, training/inference infrastructure, engineering.
- `applied_ai_product_eng` — Applied AI, developer platform, product engineering.
- `policy_governance_econ` — Policy, legal, national security, economics/societal impacts.
- `leadership_ops` — Executives, operations, finance, people, GTM/commercial.
- `other` — Unclassified or cross-functional roles pending review.

### 2.3 Source Status (`sources[].status`)
Absence, ambiguity, staleness, and denial are **first-class states**, never silently collapsed into "empty":

| Status | Meaning | Eligible for Scheduled Fetch? |
|---|---|---|
| `verified_feed` | Single-author RSS/Atom/JSON Feed verified as structured feed XML/JSON | Yes (`rss_conditional_get`) |
| `blog_no_feed` | Active blog confirmed, no working feed discovered | No (`disabled`; optional opt-in later) |
| `personal_site_only` | Static bio, academic page, or portfolio without blog posts | No (`disabled`) |
| `no_public_blog_found` | Searched and none found yet (does **not** prove none exists) | No (`disabled`) |
| `ambiguous` | Potential domain collision or uncorroborated authorship | No (`disabled`) |
| `access_denied` | HTTP 403/429/bot challenge (e.g., Cloudflare); never bypassed | No (`disabled`) |
| `stale` | Previously healthy feed failing beyond threshold or aged evidence | Yes (backoff schedule) |
| `gone` | Permanent 404/410 or domain NXDOMAIN after grace retries | No (`disabled`) |
| `opted_out` | Removed or paused per author/owner takedown request | Never (`disabled`, suppressed) |

Company-hosted research articles and single essays (e.g., `anthropic.com`, `openai.com`, `transformer-circuits.pub`, `alignment.anthropic.com`, `red.anthropic.com`, `distill.pub`) are **never** counted as personal blogs or personal RSS feeds.

---

## 3. Stable Identities & Cross-Lab Deduplication

The existing seed datasets use org-scoped IDs (`anth_*` and `oai_*`) and contain **`15` shared normalized name strings** across `637` raw rows (`622` distinct normalized names; shared name strings may still refer to different humans, and some represent cross-lab moves appearing as `confirmed_current` in one lab and `former` in another). Org-prefixed IDs break when researchers move between labs.

- **`person_id`** (`^p_[a-z0-9]+(?:-[a-z0-9]+)*$`): Org-independent slug (e.g., `p_ada-lin`). On real collision, disambiguate with a stable numeric suffix (`p_alex-chen-2`). Never rename when affiliation changes; retain prior seed IDs inside `external_ids.legacy_import_ids[]`.
- **`source_id`** (`^s_[a-z0-9-]+_[a-f0-9]{8}$`): `s_<person_slug>_<sha256(key)[:8]>`, where `key` is canonical `feed_url`, else canonical `site_url`, else `<person_id>|none`.
- **`item_id`** (`^i_s_[a-z0-9-]+_[a-f0-9]{8}_[a-f0-9]{12}$`): `i_<source_id>_<sha256(canonical_url)[:12]>`.
- **Canonical URL normalization** (for ID hashing & dedup): lowercase scheme/host, require `https://`, strip URL fragments and tracking query params (`utm_*`, `ref`, `fbclid`, `gclid`), drop default `:443`, normalize trailing slash carefully without breaking path semantics. Never rewrite intentionally double-slashed upstream URLs without verifying feed resolution.
- **Deterministic import & dedup rule:**
  1. Never auto-merge two records purely on name similarity; require shared ORCID, OpenAlex ID, GitHub login, personal domain, or explicit human review mapping file (`imports/merges.yaml`).
  2. Reject shared-domain multi-author feeds (`multi_author_shared_domain: true`, e.g., LessWrong/Alignment Forum root feeds) from `verified_feed`.
  3. Filter out any person/URL listed in `registry/opt_outs.yaml` before building exports.

---

## 4. Registry Format & Reproducible Generated Outputs

- **Human PR-editable source of truth (v0.1):** One file per person (`registry/people/<person_id>.yaml`), restricted to the JSON-compatible YAML subset so diffs are minimal, PR reviews stay clean, and JSON Schema Draft 2020-12 validates cleanly. *(Phase 0 uses `.json` synthetic fixtures so validation runs strictly on Python 3.9 stdlib with zero third-party installs.)*
- **Reproducible generated artifacts** (built deterministically from `registry/` + collector state):
  - `people.json` & `people.csv` (flattened current affiliation summary + full counts)
  - `sources.json` (all sources with explicit status)
  - `feeds.opml` (valid OPML 2.0 containing **only** `status == "verified_feed"` sources, grouped by `org_id` / `role_track`)
  - `latest_updates.json` (metadata-only citations sorted `published_at DESC NULLS LAST, fetched_at DESC`)
  - `source_health.json` (per-source check state, conditional-GET metadata, staleness flags)
  - `frontier_ai_researchers.sqlite` (read-only indexed snapshot with optional FTS5 on `canonical_name`, `aliases`, `topics`, and `title`)
  - `manifest.json` (snapshot ID, generation timestamp, `registry_commit`, counts, SLA hours, SHA-256 checksums, byte sizes)

---

## 5. Freshness, Dates & Anti-Guessing Semantics

Every timestamp has one unambiguous meaning:

| Field | Scope | Meaning & Rules |
|---|---|---|
| `published_at` | `update_item` | Feed-reported publication time (`exact` RFC 3339 UTC, `date_only` `YYYY-MM-DD`, or `null` when missing). **Never synthesize from `fetched_at` in the feed parser** (exact equality can legitimately occur on an immediate fetch, so equality alone is not treated as proof of guessing). |
| `published_at_precision` | `update_item` | Explicit enum: `exact`, `date_only`, or `unknown` (requires `published_at: null`). |
| `updated_at` | `update_item` | Feed-reported revision time, nullable. |
| `first_seen_at` | `update_item` | First UTC timestamp our collector observed this `item_id`. |
| `fetched_at` | `update_item` | Most recent UTC timestamp this item was refreshed in a snapshot. |
| `evidence_checked_at` | `affiliation` / `source` | ISO date a human or verified script last corroborated the link/affiliation. Flags `affiliation_stale: true` if older than **180 days**. |
| `last_checked_at` | `source_health` | Most recent collector attempt (including `304`, `403`, `503`, timeout). |
| `last_success_at` | `source_health` | Most recent successful `200`/`304` response. |
| `stale` / `stale_reason` | `source_health` | Boolean + enum (`snapshot_expired`, `feed_failing`, `no_recent_success`, `evidence_aged`, `access_denied`, `null`). |

**Snapshot staleness:** If `now_utc - manifest.generated_at > manifest.staleness_sla_hours` (default `24h`), every MCP query returns `snapshot_stale: true` explicitly rather than pretending stale data is live.

**Sorting & windowing:** `latest_updates` sorts by `(published_at IS NULL ASC, normalized_published_utc DESC, fetched_at DESC, item_id ASC)`. When `days` is supplied, items with `published_at == null` are excluded from the strict date-window query (never smuggled in using `fetched_at`).

---

## 6. Bounded Update Pipeline & SSRF/Safety Controls

- **Runner:** Scheduled GitHub Actions workflow every `6–12` hours (zero dependency on an owner's Mac), plus manual `workflow_dispatch`.
- **No commit spam on `main`:** Collector writes immutable snapshot artifacts to GitHub Releases / release branch (`snapshots/` tag or Pages CDN) and updates a small `latest-manifest.json` pointer. Only human-reviewed registry changes commit to `main` (e.g., via scheduled PRs if proposing newly discovered feeds or status downgrades).
- **HTTP politeness:**
  - Descriptive `User-Agent` with repo URL and contact reference.
  - Conditional GET using persisted `ETag` and `If-Modified-Since` (`304 Not Modified` updates `last_checked_at` and `last_success_at` without re-parsing).
  - Respect `robots.txt` per host (`Disallow`, `Crawl-Delay`), max 1 concurrent request per host, `>= 1.5s` spacing (`>= 2s` optional for shared platforms); fail closed on non-`404`/`410` errors and HTML/challenge `200` responses.
  - `site_only_opt_in` is **disabled by default in v0.1** (RSS/Atom/JSON Feed only).
- **Hard resource & security limits:**
  - Max `2 MB` response body per feed, `10s` connect/read timeout, max `3` redirects, `https://` only.
  - Strict TLS certificate validation (no `verify=False`).
  - **Anti-SSRF & DNS rebinding guard:** Resolve hostname DNS **once** per hop and reject **all** non-global addresses (loopback, RFC 1918 private, link-local, carrier-grade NAT, multicast, reserved, IPv6 unique-local, and cloud metadata `169.254.169.254`). Connect directly to the **exact validated public IP** while preserving the original hostname for TLS SNI, certificate hostname verification, and the HTTP `Host` header. Re-resolve and re-pin on **every** redirect hop, with **no second uncontrolled DNS resolution**.
  - **No anti-bot bypass:** HTTP `403`/`429`/CAPTCHA challenges transition the source to `access_denied` (or exponential backoff for transient `429`/`5xx`, circuit-breaking to `stale` after `3` consecutive failures).
  - **Safe XML parsing:** Use `defusedxml` (or equivalent entity-expansion hardening) in Phase 2 collector; reject XML external entities (XXE) and DTD bombs.
  - **No raw HTML retention:** Parse title, canonical link, and feed-reported dates into memory, discard body immediately.

---

## 7. Minimal Read-Only MCP Server Specification

### 7.1 Official Python SDK & Version Compatibility Status
- Official repo: [`modelcontextprotocol/python-sdk`](https://github.com/modelcontextprotocol/python-sdk)
- Official run docs: [`docs/run/index.md`](https://github.com/modelcontextprotocol/python-sdk/blob/main/docs/run/index.md) (`mcp.run()` is synchronous, blocks for lifecycle, defaults to `stdio`, and must sit under `if __name__ == "__main__":`).

| Track | Constraint | High-Level Server API | Spec / Wire Notes | Status |
|---|---|---|---|---|
| **v1.x maintenance** | `mcp>=1.27.2,<2` | `from mcp.server.fastmcp import FastMCP` | Stateful protocol line; `1.27.2` patches CVE-2026-52869 (auth bypass on SSE/Streamable HTTP) | **UNRESOLVED** — not installed or tested yet |
| **v2.x current** | `mcp==2.4.1` (exact pin in `pyproject.toml` + `uv.lock`) | `from mcp.server import MCPServer` | Aligned with `2026-07-28` stateless MCP spec, `snake_case` fields, native `Client`, Python ≥3.11 | **INSTALLED & TESTED** over `stdio` with official Python SDK `Client` (GUI clients not manually tested yet) |

> **Architectural isolation:** All query logic (`list_people`, `get_person`, `latest_updates`, `get_source_health`, cursor encoding, staleness calculation, URL-parameter rejection) lives in a **pure Python stdlib module** (`query.py`). The MCP SDK wrapper is `<100` lines, so switching between `mcp>=1.27.2,<2` and `mcp>=2.0,<3` after Phase 1 client-matrix testing requires changing only the thin adapter.
>
> **Still unresolved before broader client claims:** (1) tested compatibility matrix across GUI MCP clients (Claude Desktop, Codex, Antigravity CLI — only the official `mcp==2.4.1` Python SDK `stdio` client is automatically tested today), and (2) code/data license pairing (pending owner approval).

### 7.2 Transport & Snapshot Acquisition Plan
- **v0.1 (offline MCP serving):** Local `stdio` transport reading strictly **offline** from a local snapshot directory or SQLite file. Zero open network ports, zero outbound HTTP calls, zero SSRF surface, and zero owner-Mac dependency.
- **Snapshot acquisition (separate CLI updater/cache):** A standalone CLI updater command downloads immutable snapshot artifacts and verifies SHA-256 checksums against `manifest.json` before atomically swapping the local cache. It accepts **only** the fixed trusted repository release/manifest URL (never arbitrary hosts or user-supplied URLs).
- **v0.2+ (optional):** Read-only hosted **Streamable HTTP** endpoint serving the exact same immutable snapshot (with rate limiting, strict `Origin`/Host validation, and read-only SQLite mode).

### 7.3 Tool Contracts (Read-Only)
All tools reject unknown/arbitrary `url` parameters with `UNSUPPORTED_PARAMETER`. Every list/query tool (`list_people`, `latest_updates`, `get_source_health`) enforces bounded pagination (`limit` default `20`, range `1–100`, optional opaque `cursor`). Cursors are URL-safe base64 JSON tokens encoding `{offset, snapshot_id, query_hash}` and are **strictly validated**: malformed tokens, mismatched `snapshot_id`, mismatched `query_hash`, negative offsets, and out-of-range offsets must fail explicitly with `INVALID_CURSOR`, `SNAPSHOT_MISMATCH`, or `CURSOR_QUERY_MISMATCH`.

1. **`list_people(company?, role_track?, topic?, affiliation_status?, query?, limit=20, cursor?)`**
   - Searches/lists registered people with matching affiliation summary, `affiliation_stale` boolean, `source_statuses[]`, and `verified_feed_count`.
2. **`get_person(person_id)`**
   - Returns full metadata for one `person_id`, all historical/current affiliations with `evidence_url` and `evidence_checked_at`, and all sources joined with current health/staleness state.
3. **`latest_updates(person_id?, company?, role_track?, topic?, affiliation_status?, days?, limit=20, cursor?)`**
   - Returns compact metadata-only citations (`item_id`, `source_id`, `person_id`, `canonical_name`, `title`, `canonical_url`, `published_at`, `published_at_precision`, `fetched_at`, `source_stale`, `source_stale_reason`, `topics`) plus `snapshot_id`, `snapshot_stale`, `content_policy: "metadata_only"`, and `next_cursor`.
   - Zero unbounded aggregation, zero full-text article bodies.
4. **`get_source_health(source_id?, status?, stale_only=false, limit=20, cursor?)`**
   - Returns paginated per-source `status`, `last_checked_at`, `last_success_at`, `http_status`, `consecutive_failures`, `stale`, `stale_reason`, and `fetch_policy`, alongside `snapshot_generated_at`, `staleness_sla_hours`, and `next_cursor`.

Exact verified request/response fixtures live in [`examples/mcp_tool_io.json`](examples/mcp_tool_io.json).

---

## 8. Public Artifact & Release Strategy

- **Semantic versioning:** Schema/tool contracts follow SemVer (`0.1.0` → `1.0.0`). Snapshots use immutable UTC IDs (`snap_YYYYMMDDTHHMMSSZ`).
- **Distribution channels (v0.1+):**
  - GitHub Releases attaching `people.json`, `people.csv`, `sources.json`, `feeds.opml`, `latest_updates.json`, `source_health.json`, `frontier_ai_researchers.sqlite`, and `manifest.json` (with SHA-256 checksums).
  - Lightweight Python package (`uvx` / `pip`) shipping the `stdio` MCP server; users fetch or pin a verified snapshot manifest.
- **No owner-Mac dependency:** CI builds, validates, collects, and publishes artifacts autonomously.

---

## 9. Key Tradeoffs

| Choice | Gain | Cost / Limitation |
|---|---|---|
| Static snapshots vs live MCP fetching | Fast, deterministic, zero SSRF at query time, works offline, zero load on researcher blogs | Updates lag by collector cron cadence (`6–12h`) |
| One file per person (`registry/people/*.yaml`) | Low merge-conflict rate, clean PR diffs, human-readable provenance | More small files to scan during build (negligible at <5,000 people) |
| Metadata-only (no HTML/body storage) | Clean copyright/privacy posture, tiny snapshots, fast queries | Users click through `canonical_url` for full reading; no full-body semantic search |
| Explicit `unknown` dates (`null`) | High epistemic integrity; no misleading "posted today" bugs | Undated posts drop out of strict `days=N` filters |
| Thin MCP adapter over stdlib `query.py` | Easy v1↔v2 SDK swap, zero-install offline testability | Slight extra wrapper layer (~50–80 lines) |

---

## 10. v0.1 Acceptance Checklist & Tests

- [x] **Phase 0 (Offline Design):** All 5 schema files well-formed; 4 synthetic person fixtures + 4 items + 5 health records + manifest pass **subset stdlib structural checks** (not full Draft 2020-12 `jsonschema`), referential integrity, count-only privacy lint, OPML round-trip, SQLite `:memory:` query parity, strict cursor-rejection checks, and arbitrary-URL rejection (`python3 scripts/validate_design_fixtures.py`).
- [ ] **Phase 1 (Seed Scope & Core MCP):**
  - [ ] Owner approves scope (researchers-only vs full staff; alumni/uncertain defaults), license pairing, and manual review of the `15` shared normalized name strings.
  - [ ] Full `jsonschema` Draft 2020-12 validator runs in CI (replacing the Phase 0 stdlib subset checker).
  - [ ] Deterministic importer generates `registry/people/*.yaml` with zero PII leakage (count-only check: `0` emails, `0` phones, `0` redirect-proxy URLs, `0` raw HTML tags).
  - [ ] `people.csv`, `sources.json`, `feeds.opml`, and `manifest.json` match exact source counts and pass CI schema validation.
  - [ ] MCP SDK version pinned after testing target client matrix; offline `stdio` server + separate trusted-release CLI updater pass tests across all 4 tools (including bounded `limit`, invalid/mismatched/negative/out-of-range cursor errors, and arbitrary `url` rejection).
- [ ] **Phase 2 (Bounded Collector & Snapshots):**
  - [ ] Anti-SSRF & DNS-rebinding unit tests verify non-global IP rejection, direct connect to pinned validated IP with original TLS SNI/Host preservation, and re-resolution/re-pinning on every redirect hop.
  - [ ] Conditional-GET (`304 Not Modified`), `403`/`429` circuit-breaker, max-body (`2 MB`), timeout, and XXE tests pass.
  - [ ] Scheduled GitHub Actions workflow publishes signed/checksummed snapshot artifacts with zero commits pushed to `main` by the collector.
