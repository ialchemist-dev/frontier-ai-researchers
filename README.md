# Frontier AI Researchers

**Status:** Phase 0 — Design & Offline Schema Validation Complete (public design initialization; no real dataset import, live fetching, or operational MCP server).

An independent, open-source-ready public registry of frontier AI researchers and practitioners, their verified professional writing sources (personal blogs, newsletters, and RSS/Atom feeds), and a thin read-only **Model Context Protocol (MCP)** server backed by immutable static snapshots.

## Why This Exists

- **Independent resource, not a private dump:** Decoupled from Focu or any owner's running machine. The planned public registry will support CSV/JSON/OPML/SQLite artifacts and a read-only MCP server. This initial public repository contains design and synthetic fixtures only.
- **Evidence-backed and explicitly uncertain:** Every affiliation (`confirmed_current`, `alumni`, `uncertain`) and source (`verified_feed`, `blog_no_feed`, `personal_site_only`, `no_public_blog_found`, `ambiguous`, `access_denied`, `stale`, `gone`, `opted_out`) carries provenance and `evidence_checked_at`. Missing, stale, or blocked sources are labeled explicitly instead of guessed.
- **Metadata only, respectful by design:** Indexes only publicly published URLs, plain-text titles, reported publication dates, and health status. Zero raw HTML, zero scraped article bodies, zero personal emails/phones/addresses, and zero bot-protection bypasses.

> **Important scope caveat:** This registry is a curated, publicly discoverable directory — **not** an exhaustive company roster. Existing seed research snapshots (as of `2026-12-24`) hold `637` raw rows (`316` Anthropic, `321` OpenAI) with `15` shared normalized name strings (`622` distinct normalized names; shared names may still refer to different humans), `455` `confirmed_current` affiliation records across technical and non-technical staff, `155` current personal blogs/newsletters, and `95` verified RSS/Atom feeds. Real records are **not** imported until the scope, license, and cross-lab identity decisions in [`docs/DESIGN_PROPOSAL.md`](docs/DESIGN_PROPOSAL.md) are approved.

## Architecture at a Glance

```text
PR-editable registry (YAML/JSON)
  -> deterministic validator + privacy/hygiene lint
  -> scheduled GitHub Actions bounded RSS/Atom conditional GET (no arbitrary crawl)
  -> immutable versioned snapshot artifacts (JSON, CSV, OPML, SQLite, SHA-256 manifest)
  -> thin read-only MCP server (stdio first; optional hosted Streamable HTTP later)
```

## Example MCP Query & Response (Synthetic Fixture)

Tool call — `latest_updates`:

```json
{
  "company": null,
  "role_track": null,
  "topic": null,
  "days": null,
  "limit": 2,
  "cursor": null
}
```

Compact response (illustrative `.example` fixture; see [`examples/mcp_tool_io.json`](examples/mcp_tool_io.json)):

```json
{
  "snapshot_id": "snap_20261227T180000Z_synthetic",
  "total_matched": 4,
  "items": [
    {
      "item_id": "i_s_ada-lin_e422d85f_6020eb1cc389",
      "source_id": "s_ada-lin_e422d85f",
      "person_id": "p_ada-lin",
      "canonical_name": "Ada Lin",
      "title": "Notes on Sparse Feature Stability Across Checkpoints",
      "canonical_url": "https://adalin.example/posts/sparse-features-2026",
      "published_at": "2026-12-20T16:30:00Z",
      "published_at_precision": "exact",
      "fetched_at": "2026-12-27T18:00:00Z",
      "source_stale": false,
      "source_stale_reason": null,
      "topics": ["interpretability", "mechanistic-analysis"]
    },
    {
      "item_id": "i_s_ada-lin_e422d85f_77ca184d6005",
      "source_id": "s_ada-lin_e422d85f",
      "person_id": "p_ada-lin",
      "canonical_name": "Ada Lin",
      "title": "Measuring Evaluation Variance in Small Benchmarks",
      "canonical_url": "https://adalin.example/posts/eval-variance-notes",
      "published_at": "2026-12-10T09:15:00Z",
      "published_at_precision": "exact",
      "fetched_at": "2026-12-27T18:00:00Z",
      "source_stale": false,
      "source_stale_reason": null,
      "topics": ["evaluations"]
    }
  ],
  "next_cursor": "eyJvZmZzZXQiOjIsInNuYXBzaG90X2lkIjoic25hcF8yMDI2MTIyN1QxODAwMDBaX3N5bnRoZXRpYyJ9",
  "snapshot_stale": false,
  "content_policy": "metadata_only"
}
```

## Repository Contents (Phase 0)

| Path | Purpose |
|---|---|
| [`DESIGN.md`](DESIGN.md) | Full technical design: schemas, stable IDs, update pipeline, MCP server contract, SDK compatibility status, acceptance checklist |
| [`docs/DESIGN_PROPOSAL.md`](docs/DESIGN_PROPOSAL.md) | Decision proposal: reconciled seed counts, architecture alternatives, recommendation, open human decisions |
| [`POLICIES.md`](POLICIES.md) | Privacy, metadata-only/no-raw-HTML, takedown/opt-out, safe crawling, and licensing policies |
| [`ROADMAP.md`](ROADMAP.md) | Phased project tracker, milestones, acceptance gates, and maintenance cadence |
| [`schemas/`](schemas/) | JSON Schema Draft 2020-12 definitions for `person`, `source`, `update_item`, `source_health`, and `snapshot_manifest` |
| [`examples/`](examples/) | Strictly synthetic `.example` fixtures and MCP tool request/response examples |
| [`scripts/validate_design_fixtures.py`](scripts/validate_design_fixtures.py) | Zero-dependency Python 3.9+ stdlib subset structural checker (not full Draft 2020-12 `jsonschema`, which runs in Phase 1 CI): schema subset checks, count-only privacy lint, OPML round-trip, SQLite query & cursor-guard parity |

## Verify Offline (No Installs or Network)

```bash
python3 scripts/validate_design_fixtures.py
```

## License

License selection is pending; public visibility is not a license grant (recommended pairing in [`POLICIES.md`](POLICIES.md): `Apache-2.0` for code/schemas + `CC-BY-4.0` or `CC0-1.0` for registry metadata).
