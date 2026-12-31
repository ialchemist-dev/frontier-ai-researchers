# Frontier AI Researchers

A small, independent project to help anyone follow the publicly discoverable personal blogs, newsletters, and RSS feeds of Anthropic and OpenAI employees.

## [Browse the people and writing sources →](PEOPLE.md)

**142 people** (88 Anthropic, 54 OpenAI) · **95 verified RSS/Atom feeds**. Curated snapshot checked on December 24, 2026. [Machine-readable directory](registry/people.json).

## Local Read-Only MCP Server (Phase 1)

Requires `uv` and Python 3.11+. Uses the pinned official Python SDK (`mcp==2.4.1`, isolated `.venv`, no global installs). No network calls happen during MCP queries.

```bash
uv sync --locked --python 3.12
```

Example local `stdio` MCP config (absolute paths for your clone):

```json
{
  "mcpServers": {
    "frontier-ai-researchers": {
      "command": "/ABSOLUTE/PATH/TO/frontier-ai-researchers/.venv/bin/frontier-ai-researchers-mcp",
      "args": []
    }
  }
}
```

Tools exposed (all read-only, no arbitrary URL fetching): `list_people`, `get_person`, `latest_updates`, and `get_source_health`. When no local refresh cache exists, `latest_updates` returns `collection_state: "not_collected"` rather than claiming no posts exist. Registry `checked_on` dates remain separate from feed collection freshness.

## Explicit Local Feed Refresh (Optional, Separate CLI)

To populate `~/.cache/frontier-ai-researchers` with metadata-only titles, canonical URLs, and reported dates from the **94** pre-verified `https://` feeds (the 1 `http://` feed is marked `skipped_non_https`):

```bash
.venv/bin/frontier-ai-researchers-refresh --dry-run
.venv/bin/frontier-ai-researchers-refresh --limit-feeds 3
```

No automatic schedule or remote publication is enabled.

## Verify Offline

```bash
uv run pytest -v
python3 scripts/validate_registry.py
python3 scripts/validate_design_fixtures.py
```

## Limitations & Status

- **Verified client matrix:** Only the official `mcp==2.4.1` Python SDK `stdio` client has been tested automatically; Claude Desktop, Codex, and Antigravity GUI integrations have not been manually tested yet.
- **Live refresh status:** The curated directory (`142` people, `95` verified feeds) and offline `stdio` MCP queries work. On December 30, 2026, an initial 3-source live attempt failed (`attempted=3, failed=3, cached_items=0`) before the closed-socket `read1()` fix; after the fix, a bounded 1-source live test on a fresh registered HTTPS feed succeeded (`attempted=1, succeeded=1, healthy=1, cached_items=10` metadata-only items verified via the installed `stdio` MCP client; temp cache deleted). A full 94-feed sweep has not been run.
- Only public professional writing sources are in scope; not an exhaustive employee roster or live affiliation check.
- Automated scheduled collection and hosted Streamable HTTP are not enabled.
- License selection is pending owner approval.

See [design](DESIGN.md), [roadmap](ROADMAP.md), [privacy policy](POLICIES.md), and [synthetic examples](examples/).
