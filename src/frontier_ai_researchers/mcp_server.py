"""Thin read-only stdio MCP server backed by the real curated registry and local cache.

Uses the official `mcp` Python SDK (`MCPServer`, v2.x). Zero outbound network calls.
Stdout is strictly reserved for MCP JSON-RPC framing; diagnostics go to stderr.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import __version__
from .cache import CacheError, default_cache_dir, load_snapshot
from .query import DEFAULT_LIMIT, QueryEngine, QueryError
from .registry import Registry, load_registry

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _call(fn, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except QueryError as exc:
        raise ToolError(f"{exc.code}: {exc.message}") from exc
    except CacheError as exc:
        raise ToolError(f"CACHE_ERROR: {exc}") from exc


def build_server(registry_path: Path | None = None, cache_dir: Path | None = None) -> MCPServer:
    """Create the read-only MCPServer bound to real `registry/people.json`."""
    registry: Registry = load_registry(registry_path)
    resolved_cache = (cache_dir or default_cache_dir()).expanduser().resolve()

    def _engine() -> QueryEngine:
        snapshot = load_snapshot(resolved_cache, registry)
        return QueryEngine(registry=registry, snapshot=snapshot)

    server = MCPServer(
        name="frontier-ai-researchers",
        version=__version__,
        instructions=(
            "Read-only directory and metadata-only update tracker for curated Anthropic and OpenAI "
            "employees with verified public blogs or newsletters. Registry checked date is separate "
            "from feed freshness. No arbitrary URL fetching is supported; if collection_state is "
            "'not_collected', updates have not been fetched locally yet (run frontier-ai-researchers-refresh)."
        ),
    )

    @server.tool(
        name="list_people",
        title="List curated people",
        description=(
            "List or search the curated public directory (real registry/people.json). "
            "Supports filtering by company, source_type, has_rss, and substring query, "
            "with bounded pagination (limit 1..100, default 20) and snapshot/query-bound cursor."
        ),
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def list_people(
        company: str | None = None,
        source_type: str | None = None,
        has_rss: bool | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return _call(
            _engine().list_people,
            company=company,
            source_type=source_type,
            has_rss=has_rss,
            query=query,
            limit=limit,
            cursor=cursor,
        )

    @server.tool(
        name="get_person",
        title="Get person provenance and source health",
        description=(
            "Return full curated metadata, public affiliation/writing evidence URLs and dates, "
            "source health, and up to 10 cached metadata-only updates for one registered person_id."
        ),
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def get_person(person_id: str) -> dict[str, Any]:
        return _call(_engine().get_person, person_id=person_id)

    @server.tool(
        name="latest_updates",
        title="List latest metadata-only post updates",
        description=(
            "List cached metadata-only post citations (titles, canonical URLs, reported dates; "
            "no raw HTML or article bodies). Returns collection_state='not_collected' when no local "
            "refresh snapshot exists yet — never claims 'no posts'."
        ),
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def latest_updates(
        person_id: str | None = None,
        company: str | None = None,
        source_type: str | None = None,
        days: int | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return _call(
            _engine().latest_updates,
            person_id=person_id,
            company=company,
            source_type=source_type,
            days=days,
            limit=limit,
            cursor=cursor,
        )

    @server.tool(
        name="get_source_health",
        title="Get feed collection health",
        description=(
            "Return paginated per-source feed health, explicit not_collected/no_feed/"
            "skipped_non_https/access_denied/robots_disallowed/failed/healthy states, "
            "status summary counts, and staleness flags."
        ),
        annotations=READ_ONLY_ANNOTATIONS,
    )
    def get_source_health(
        source_id: str | None = None,
        person_id: str | None = None,
        company: str | None = None,
        status: str | None = None,
        stale_only: bool = False,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return _call(
            _engine().get_source_health,
            source_id=source_id,
            person_id=person_id,
            company=company,
            status=status,
            stale_only=stale_only,
            limit=limit,
            cursor=cursor,
        )

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Run the Frontier AI Researchers local read-only stdio MCP server."
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=None,
        help="Path to curated registry/people.json (defaults to repo registry/people.json).",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Path to local refresh snapshot cache directory (defaults to ~/.cache/frontier-ai-researchers).",
    )
    args = parser.parse_args(argv)
    try:
        server = build_server(registry_path=args.registry, cache_dir=args.cache_dir)
    except Exception as exc:
        print(f"frontier-ai-researchers-mcp startup error: {exc}", file=sys.stderr)
        sys.exit(1)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
