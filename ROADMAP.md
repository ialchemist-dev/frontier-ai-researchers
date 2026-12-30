# Project Roadmap & Tracking — `frontier-ai-researchers`

**Last Updated:** `2026-12-30` | **Current Stage:** Phase 1 Local Implementation Ready (Awaiting Live Smoke & Push Review)

---

## Phase Overview

| Phase | Goal | Status | Exit Gate |
|---|---|---|---|
| **Phase 0** | Independent repo design, schemas, synthetic fixtures, policies, offline validator | **DONE** | `python3 scripts/validate_design_fixtures.py` exits `0` |
| **Phase 1** | Local read-only `stdio` MCP (`mcp==2.4.1`) over real `registry/people.json`, explicit safe refresh CLI, offline security tests | **LOCAL READY (AWAITING LIVE SMOKE & REVIEW)** | `uv run pytest` passes; root reviews live 1–3 feed smoke & push |
| **Phase 2** | Bounded GitHub Actions RSS/Atom collector, conditional GET, SSRF/XXE test suite, versioned snapshots | **PLANNED** | Anti-SSRF & backoff tests pass; 7-day dry-run with zero `main` commit spam |
| **Phase 3** | Public open-source launch (license files, contribution guide, GitHub Releases, optional `uvx` package) | **PLANNED** | Takedown contact live; external contributor PR template verified |
| **Phase 4** | Expansion (more labs/independent researchers, optional hosted read-only Streamable HTTP MCP, opt-in site monitors) | **FUTURE** | Demand & hosting cost justified |

---

## Phase 0 Checklist (Completed)

- [x] Reconcile baseline dataset counts read-only (`316` Anthropic, `321` OpenAI, `637` raw rows / `15` shared normalized name strings / `622` distinct normalized names, `455` current affiliations, `155` current personal blogs/newsletters, `95` verified RSS/Atom feeds).
- [x] Define JSON Schema Draft 2020-12 contracts in [`schemas/`](schemas/).
- [x] Create 100% synthetic `.example` fixtures + verified MCP tool I/O examples in [`examples/`](examples/).
- [x] Write [`README.md`](README.md), [`DESIGN.md`](DESIGN.md), [`POLICIES.md`](POLICIES.md), and [`docs/DESIGN_PROPOSAL.md`](docs/DESIGN_PROPOSAL.md).
- [x] Verify offline with zero-dependency Python 3.9+ stdlib subset structural checker (`scripts/validate_design_fixtures.py`; full `jsonschema` Draft 2020-12 CI runs in Phase 1).

## Pending Human Decisions (Blocking Phase 1)

- [ ] **Scope:** Technical researchers + engineers only vs all staff (with `role_track` filter); default visibility of `alumni` and `uncertain` rows.
- [ ] **Identity Review:** Approve manual merge/keep-separate decisions for the `15` shared normalized name strings (Anthropic ↔ OpenAI).
- [ ] **Licensing:** Choose code license (`Apache-2.0` recommended) + registry data license (`CC-BY-4.0` vs `CC0-1.0`).
- [x] **MCP SDK Pin:** Pinned exact `mcp==2.4.1` with reproducible `uv.lock` in isolated `.venv`; tested over `stdio` via official SDK `Client` (GUI client matrix still untested).
- [ ] **Public Launch Timing:** Public initial design repository approved; confirm production dataset launch and enable a public contact/takedown channel.

## Ongoing Maintenance Cadence (Post-v0.1)

- **Automated (6–12h):** Scheduled collector refreshes conditional-GET snapshots; opens an issue or PR only when feeds break repeatedly or return `404`/`410`.
- **Quarterly:** Re-verify `evidence_checked_at` for entries older than `180` days and review `uncertain` / `access_denied` queues.
- **As needed:** Process community PRs and opt-out/takedown requests within the SLA in [`POLICIES.md`](POLICIES.md).
