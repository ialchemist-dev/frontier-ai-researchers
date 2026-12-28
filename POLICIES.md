# Governance, Privacy & Data Policies

**Status:** Draft v0.1 (Pending owner sign-off on licensing before public release)

---

## 1. Privacy & Data Minimization

- **Allowed fields:** Publicly self-attested or officially attributed professional names, aliases, current/former public affiliations, role titles, public technical topics, and publicly listed professional writing URLs/feeds.
- **Strictly forbidden:**
  - Personal email addresses, phone numbers, home addresses, or private messaging handles.
  - Family, health, medical-leave, financial, or other sensitive personal details (even if publicly mentioned in press).
  - Private drafts, credentials, API keys, cookies, session tokens, internal notes, or raw user logs.
  - Unaudited scraped dumps or redirect proxy URLs (e.g., search-grounding redirect proxies, link shorteners).
- **Automated enforcement:** Every PR and release build runs a count-only privacy linter that fails CI on matched PII patterns without echoing sensitive substrings in public logs.

## 2. Copyright, Metadata-Only & No Raw HTML

- **Metadata only:** Snapshots store only `canonical_url`, plain-text `title` (`<= 300` chars), feed-reported `published_at`/`updated_at`, `fetched_at`, `topics`, and operational health fields.
- **Zero bulk content reproduction:** Never store, redistribute, or serve raw HTML, full article bodies, paywalled excerpts, images, or full-text RSS `<content:encoded>` payloads.
- **Attribution:** Every MCP response returns `canonical_url` and `canonical_name` so readers always visit the author's primary site.

## 3. Takedown & Opt-Out Policy

- Any researcher or site owner may request removal, URL correction, or fetch opt-out by opening a repository issue/PR (or using the maintainer contact listed at public release).
- **Target SLA:** Best-effort acknowledgment within **48 hours** and suppression within **7 days** (faster for urgent privacy issues).
- **Permanent suppression:** Removed/opted-out people or URLs are recorded in `registry/opt_outs.yaml` using minimal identifiers (hashed URL or `person_id` only, no personal contact details) so future imports and collectors never re-add them automatically. Source status is marked `opted_out` (or the record is tombstoned per request).
- **History note:** Snapshot releases generated after opt-out exclude suppressed entries immediately; prior immutable release assets are retracted if requested for privacy reasons.

## 4. Safe Crawling & Bot-Protection Compliance

- Respect `robots.txt` (`Disallow`, `Crawl-Delay`), conditional GET (`ETag` / `If-Modified-Since`), and conservative per-host rate limits.
- **No bypassing:** Never attempt to bypass Cloudflare, CAPTCHAs, paywalls, authentication walls, `403`/`429` blocks, or anti-bot challenges. Blocked sources are transparently labeled `access_denied`.
- **No arbitrary fetching:** Collector fetches only human-reviewed, PR-merged `verified_feed` URLs (`https://` only). MCP tools accept zero arbitrary URLs.
- **No guessing:** Missing `published_at` stays `null` (`published_at_precision: "unknown"`); shared-domain multi-author feeds are never assigned to a single person.

## 5. Licensing (Decision Pending Before Public Release)

No license file is committed yet pending owner approval. Recommended dual-license pairing for public open-source launch:
- **Code, scripts, and JSON schemas:** `Apache-2.0` (permissive with explicit patent grant).
- **Curated registry metadata (facts, URLs, taxonomy):** `CC-BY-4.0` (attribution) or `CC0-1.0` (maximum reuse).
- **Third-party writing:** Remains 100% under each author's original copyright; this registry distributes metadata pointers only.
