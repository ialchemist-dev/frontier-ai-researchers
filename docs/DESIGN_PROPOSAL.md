# Proposal: Frontier AI Researchers Registry & Read-Only MCP Server

**Report Type:** Proposal / Planning Report | **Date:** `2026-12-27` | **Status:** Phase 0 Complete (Design Ready for Decision)

## Opening Question & Principal Conclusion

**Question:** How should we turn the verified OpenAI and Anthropic public-blog research into a clean, maintainable, open-source repository with a simple MCP server — independent of Focu and independent of an owner's running Mac?

**Conclusion:** Build `frontier-ai-researchers` as a **Git-backed, PR-editable metadata registry** paired with a **scheduled GitHub Actions bounded RSS/Atom collector** that publishes **immutable versioned static snapshots** (JSON, CSV, OPML, SQLite, SHA-256 manifest), queried by a **thin, read-only MCP server** (`stdio` first, optional hosted Streamable HTTP later). Phase 0 schemas, policies, synthetic fixtures, and an offline validator are complete in this repository; real seed data import is intentionally paused pending four owner decisions below.

---

## 1. Objective, Constraints & Reconciled Baseline Evidence

### Objective
Publish a clear, durable, publicly useful index of frontier AI researchers and practitioners and their professional writing feeds, accessible both as static open-data files (CSV/JSON/OPML/SQLite) and via a minimal standard MCP server.

### Hard Constraints
- Independent repository — **not** a Focu dependency and **not** a private dataset dump.
- **No owner-Mac dependency** for freshness or availability.
- **Metadata only** — no raw HTML, scraped article bodies, personal emails/phones/home addresses, health/family notes, or bot-protection bypasses.
- Zero changes to the Focu project or the separate seed research workspace during design.
- Phase 0 performed zero installs or live fetches; initial design and synthetic fixtures are publicly visible; no real dataset imported.

### Reconciled Seed Dataset Counts (Read-Only Reference, As-of `2026-12-24`)

*(Verified from local CSV/OPML/stats files and `FINAL_RELEASE_SIGNOFF.md`; historical note: an earlier Focu test harvest captured `107` articles, which is neither necessarily recent nor exhaustive and serves only as motivation.)*

| Metric | Anthropic | OpenAI | Combined (Pre-Dedup) | Notes / Schema Caveats |
|---|---:|---:|---:|---|
| Directory rows (all statuses) | `316` | `321` | `637` | **`15` shared normalized name strings** / `622` distinct normalized names (shared names may still refer to different humans) |
| `confirmed_current` affiliations | `258` | `197` | `455` | Spans both technical researchers and non-technical staff (leadership, ops, policy, legal, GTM, product) |
| `uncertain` affiliations | `40` | `10` | `50` | Kept explicit; never mixed into `confirmed_current` |
| `former` (`alumni`) affiliations | `18` | `114` | `132` | Retained with provenance; supports lab-move history |
| Blogs & newsletters (all statuses) | `112` | *N/A in current export* | — | OpenAI's packaged blog CSV covers `confirmed_current` only and omits the `employment_status` column |
| `confirmed_current` personal blogs/newsletters | `101` (`93`+`8`) | `54` (`46`+`8`) | `155` | Excludes company-hosted single essays (e.g., `2` OpenAI essays) |
| Non-empty RSS column (all statuses) | `69` (`rss_feed_url`) | `65` (`rss_url`) | — | Field names differ across seed CSVs; OpenAI's older `43` stats count reflects a narrower `all_sites_with_verified_rss` scope |
| Verified live `confirmed_current` RSS/Atom (OPML) | `61` | `34` | `95` | Ready candidates for Phase 1 review |
| Columns in directory CSV | `29` | `25` | — | Anthropic has `aliases`, `http_status`, `function_category` (12); OpenAI has `function_area` (8), `team_role`, `qa_status` |

**Why cross-lab identity review is mandatory:** Among the `15` shared normalized name strings, some entries represent different humans with the same name while others appear to be lab moves (`confirmed_current` in one lab and `former` in another). Importing org-prefixed IDs (`anth_*`, `oai_*`) directly or auto-merging by name would either split one researcher across two records or wrongly merge two distinct people.

---

## 2. Success Criteria (v0.1 Measurable vs Open)

**Measurable Acceptance Criteria:**
- `0` PII/email/phone/raw-HTML/redirect-proxy matches in automated count-only lint.
- `100%` of registry records pass full `jsonschema` Draft 2020-12 CI validation (replacing Phase 0's subset stdlib checker) with valid `evidence_checked_at`.
- `100%` parity between generated `people.json`, `feeds.opml`, `manifest.json`, and SQLite index.
- Collector enforces conditional GET, `robots.txt`, max body/timeout/redirects, XXE defense, and DNS-rebinding-safe anti-SSRF (validate once, connect to pinned public IP preserving SNI/Host, re-pin every redirect).
- MCP server serves strictly offline via the official Python SDK (snapshots fetched separately by a fixed trusted-release CLI updater), enforces bounded pagination and strict cursor rejection (`INVALID_CURSOR` / `SNAPSHOT_MISMATCH`), separates `published_at` from `fetched_at`, surfaces `stale` flags, and rejects arbitrary URLs.

**Questions Requiring Exploration / Human Judgment:**
- Whether v0.1 defaults to `technical_researcher` + `research_engineer_infra` or includes all staff tracks with filters.
- Whether `mcp>=2.0,<3` works cleanly across all target MCP clients vs pinning `mcp>=1.27.2,<2`.

---

## 3. Architecture Alternatives

| Dimension | Option A: Live-Fetching MCP Server | Option B (Recommended): Static-Snapshot Git Registry + Thin Read-Only MCP | Option C: Hosted Database / Custom API First |
|---|---|---|---|
| **Mechanism** | MCP fetches researcher RSS/blogs on demand per query | PR-editable YAML/JSON + GitHub Actions cron → immutable snapshots → local `stdio` MCP (optional HTTP later) | Managed DB + custom backend scraper + REST/MCP service |
| **Owner-Mac Independence** | Yes (local execution) | **Yes** (CI builds & hosts snapshots) | Yes (requires cloud ops) |
| **Reliability & Latency** | Poor — slow, flaky, rate-limited per user call | **High** — millisecond local SQLite/JSON queries | High, if maintained |
| **Security / SSRF Surface** | High — end-user server makes live outbound requests | **Minimal** — MCP performs zero outbound fetches | Moderate — central server & secrets to harden |
| **Politeness to Authors** | Poor — multiplies traffic by number of users | **Best** — one bounded conditional-GET fetch every 6–12h | Good |
| **Cost & Maintenance** | Low infra, high breakage noise | **Near $0** (GitHub Actions + Releases) | Ongoing hosting, DB backups, monitoring |
| **Freshness** | Instant (when sites respond) | 6–12h lag (explicitly disclosed via `snapshot_stale`) | Minutes–hours |

---

## 4. Recommendation

**Adopt Option B (Static-Snapshot Git Registry + Thin Read-Only MCP Server).**

- **Rationale:** Matches a single-maintainer open-source project, protects authors' blogs from redundant traffic, eliminates SSRF at MCP runtime, provides audit-friendly PR curation, and works equally well for readers who just want an OPML/CSV download or an AI agent speaking MCP.
- **Key assumptions:** (1) `6–12h` freshness is sufficient for researcher blog posts; (2) total registry size stays under ~`5,000` people in the near term; (3) GitHub Actions free/standard quotas comfortably cover `~100–500` conditional-GET feeds twice daily.
- **What would change this recommendation:** If users strongly require sub-minute updates or real-time semantic search across large multi-source corpora, evolve into Option C's hosted read-only API/Streamable HTTP tier in Phase 4 — keeping the exact same `schemas/` and `registry/` source of truth.

### Unresolved MCP SDK Verification (Explicitly Flagged)
- Official SDK: [`modelcontextprotocol/python-sdk`](https://github.com/modelcontextprotocol/python-sdk) (`docs/run/index.md` documents `mcp.run()` defaulting to `stdio`).
- **Two active lines:** v1.x maintenance (`mcp>=1.27.2,<2`, `FastMCP`, patches CVE-2026-52869) vs v2.x (`mcp>=2.0,<3`, `MCPServer`, `2026-07-28` stateless spec, `snake_case`, Python ≥3.11).
- **Phase 0 limitation:** Because Phase 0 forbade package installs and live tests, the exact PyPI version pin and MCP client compatibility matrix remain **UNRESOLVED**. Keeping query logic in pure stdlib `query.py` decouples the design from whichever SDK line wins Phase 1 testing.

---

## 5. Execution Plan

1. **Phase 0 (Done):** Schemas, synthetic fixtures, policies, technical design, proposal, roadmap, and zero-dependency offline validator.
2. **Phase 1 (After Decisions):** Import reviewed seed records into `registry/people/*.yaml` (merging approved cross-lab overlaps), add privacy/schema CI, implement stdlib `query.py` + thin `stdio` MCP adapter, pin & test SDK against target clients.
3. **Phase 2:** Build bounded GitHub Actions collector (conditional GET, anti-SSRF, XXE defense, circuit breaker), run 7-day dry-run, publish checksummed snapshots.
4. **Phase 3:** Add chosen license files, `CONTRIBUTING.md`, issue/opt-out templates, GitHub Release automation, and optional `uvx` packaging.
5. **Phase 4 (Optional):** Add more frontier labs/independent researchers, evaluate hosted read-only Streamable HTTP MCP, consider strictly opt-in site-change monitoring.

---

## 6. Decisions Required From Owner Before Phase 1

1. **Scope & default filters:** Include all `455` current affiliation records (tagged by `role_track`) or seed only technical researchers/engineers first? Should `alumni` and `uncertain` records be included in the initial registry with explicit status flags?
2. **Cross-lab identity review:** Review and approve manual merge/keep-separate decisions for the `15` shared normalized name strings (`637` rows / `622` distinct normalized names) before generating org-independent `person_id`s.
3. **Licensing pairing:** Approve `Apache-2.0` (code/schemas) + `CC-BY-4.0` or `CC0-1.0` (registry metadata), plus takedown contact channel.
4. **Phase 1 environment & remote:** Authorize installing `mcp` (testing `>=2.0,<3` vs `>=1.27.2,<2`) and Python 3.11+ in a local venv, and confirm production dataset launch; the initial design repository is public.

### Non-Goals
- Exhaustive tracking of every employee at frontier AI labs.
- Scraping private platforms, LinkedIn, paywalled newsletters, or Cloudflare-blocked pages.
- Mirroring full-text articles or building a custom vector/RAG backend in v0.1.
- Coupling back into Focu's internal schema or runtime.
