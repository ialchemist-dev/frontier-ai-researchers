"""Real subprocess stdio MCP smoke tests using the official `mcp` Python SDK Client."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

from frontier_ai_researchers.cache import write_snapshot_atomic
from frontier_ai_researchers.registry import load_registry, make_item_id

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO_ROOT / "registry" / "people.json"


def _extract_payload(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None):
        return dict(result.structured_content)
    for block in result.content:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"No JSON payload in tool result: {result!r}")


def test_stdio_mcp_end_to_end_uncollected(tmp_path: Path):
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "frontier_ai_researchers.mcp_server",
            "--registry",
            str(REGISTRY_PATH),
            "--cache-dir",
            str(tmp_path),
        ],
    )

    async def _run() -> None:
        async with Client(params) as client:
            tools_res = await client.list_tools()
            names = sorted(t.name for t in tools_res.tools)
            assert names == ["get_person", "get_source_health", "latest_updates", "list_people"]
            for tool in tools_res.tools:
                assert tool.annotations is not None
                assert tool.annotations.read_only_hint is True
                # Verify no arbitrary URL input property exists
                props = (tool.input_schema or {}).get("properties", {})
                assert "url" not in props and "feed_url" not in props

            lp = await client.call_tool("list_people", {"limit": 5})
            assert not lp.is_error
            lp_data = _extract_payload(lp)
            assert lp_data["total_matched"] == 142
            assert len(lp_data["items"]) == 5
            assert lp_data["collection_state"] == "not_collected"

            first_id = lp_data["items"][0]["person_id"]
            gp = await client.call_tool("get_person", {"person_id": first_id})
            assert not gp.is_error
            gp_data = _extract_payload(gp)
            assert gp_data["person_id"] == first_id
            assert gp_data["provenance"]["employment_evidence_url"].startswith("http")

            lu = await client.call_tool("latest_updates", {})
            assert not lu.is_error
            lu_data = _extract_payload(lu)
            assert lu_data["collection_state"] == "not_collected"
            assert lu_data["items"] == []
            assert "notice" in lu_data

            sh = await client.call_tool("get_source_health", {"limit": 100})
            assert not sh.is_error
            sh_data = _extract_payload(sh)
            assert sh_data["summary_by_status"]["not_collected"] == 94
            assert sh_data["summary_by_status"]["skipped_non_https"] == 1
            assert sh_data["summary_by_status"]["no_feed"] == 47

            bad_person = await client.call_tool("get_person", {"person_id": "p_nonexistent"})
            assert bad_person.is_error

            bad_limit = await client.call_tool("list_people", {"limit": 101})
            assert bad_limit.is_error

    asyncio.run(_run())


def test_stdio_mcp_installed_console_entrypoint(tmp_path: Path):
    entry = REPO_ROOT / ".venv" / "bin" / "frontier-ai-researchers-mcp"
    assert entry.is_file(), f"Expected installed console script at {entry}"
    params = StdioServerParameters(
        command=str(entry),
        args=["--registry", str(REGISTRY_PATH), "--cache-dir", str(tmp_path)],
    )

    async def _run() -> None:
        async with Client(params) as client:
            tools_res = await client.list_tools()
            assert sorted(t.name for t in tools_res.tools) == [
                "get_person",
                "get_source_health",
                "latest_updates",
                "list_people",
            ]
            res = await client.call_tool("list_people", {"company": "OpenAI", "limit": 3})
            assert not res.is_error
            data = _extract_payload(res)
            assert data["total_matched"] == 54
            assert len(data["items"]) == 3

    asyncio.run(_run())


def test_stdio_mcp_with_local_snapshot_cache(tmp_path: Path):
    reg = load_registry(REGISTRY_PATH)
    target = next(p for p in reg.people if p.source_status == "verified_feed")
    write_snapshot_atomic(
        cache_dir=tmp_path,
        snapshot_id="snap_20261230T150000Z_stdio",
        generated_at="2026-12-30T15:00:00Z",
        registry_digest=reg.registry_digest,
        items=[
            {
                "item_id": make_item_id(target.source_id, "https://example.org/p1"),
                "source_id": target.source_id,
                "person_id": target.person_id,
                "title": "Sample cached post title",
                "canonical_url": "https://example.org/p1",
                "published_at": "2026-12-29T08:00:00Z",
                "published_at_precision": "exact",
                "updated_at": None,
                "fetched_at": "2026-12-30T15:00:00Z",
                "first_seen_at": "2026-12-30T15:00:00Z",
                "content_policy": "metadata_only",
            }
        ],
        health_rows=[
            {
                "source_id": target.source_id,
                "person_id": target.person_id,
                "status": "healthy",
                "fetch_policy": target.fetch_policy,
                "last_checked_at": "2026-12-30T15:00:00Z",
                "last_success_at": "2026-12-30T15:00:00Z",
                "http_status": 200,
                "etag": None,
                "last_modified": None,
                "consecutive_failures": 0,
                "stale": False,
                "stale_reason": None,
            }
        ],
    )

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "frontier_ai_researchers.mcp_server",
            "--registry",
            str(REGISTRY_PATH),
            "--cache-dir",
            str(tmp_path),
        ],
    )

    async def _run() -> None:
        async with Client(params) as client:
            lu = await client.call_tool("latest_updates", {"person_id": target.person_id})
            assert not lu.is_error
            data = _extract_payload(lu)
            assert data["collection_state"] == "collected"
            assert data["total_matched"] == 1
            assert data["items"][0]["title"] == "Sample cached post title"
            assert data["items"][0]["content_policy"] == "metadata_only"

    asyncio.run(_run())
