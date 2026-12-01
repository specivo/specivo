"""``tools/list`` stays exactly as recorded in ``snapshots/mcp_tools_list.json``.

The snapshot holds what a client sees over the in-process transport (the same
middleware as over HTTP): the lean ``tools/list`` of ``all`` and its full
listing, sorted by tool name, with names, descriptions, input schemas and
annotations; the tool names listed for each toolset (``core``, ``planning``,
``recurring``, ``admin``, ``ai-spend``), whose entries are checked to be
identical to those of ``all``; every tool's full help; the resources and
resource templates; and the setup guide in every format.

It guards refactors of how tools are registered: any change to what is
advertised fails here. When a change is intended (a new tool, an edited
description), regenerate the file and review its diff::

    SPECIVO_UPDATE_MCP_SNAPSHOT=1 uv run pytest -n 0 tests/unit/test_mcp_tools_list_snapshot.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from specivo.mcp.docs import generate_setup_guide
from specivo.mcp.server import mcp
from specivo.mcp.tool_help import FULL, tool_listing_var
from specivo.mcp.toolsets import ALL, TOOLSETS, mcp_toolsets_var, parse_toolsets

pytestmark = pytest.mark.unit

SNAPSHOT = Path(__file__).parent / "snapshots" / "mcp_tools_list.json"
_UPDATE = os.environ.get("SPECIVO_UPDATE_MCP_SNAPSHOT") == "1"


async def _listed(toolsets: str, *, full: bool = False) -> list[dict[str, Any]]:
    toolsets_token = mcp_toolsets_var.set(parse_toolsets(toolsets))
    listing_token = tool_listing_var.set(FULL) if full else None
    try:
        async with Client(mcp) as client:
            result = await client.list_tools()
    finally:
        if listing_token is not None:
            tool_listing_var.reset(listing_token)
        mcp_toolsets_var.reset(toolsets_token)
    tools = [tool.model_dump(by_alias=True, mode="json", exclude_none=True) for tool in result.tools]
    return sorted(tools, key=lambda tool: tool["name"])


async def _current() -> dict[str, Any]:
    everything = await _listed(ALL)
    by_name = {tool["name"]: tool for tool in everything}
    toolsets: dict[str, list[str]] = {}
    for name in TOOLSETS:
        listed = await _listed(name)
        # A toolset's listing is a subset of ``all`` with byte-identical entries,
        # so the snapshot records only its names.
        assert listed == [by_name[tool["name"]] for tool in listed], name
        toolsets[name] = [tool["name"] for tool in listed]
    async with Client(mcp) as client:
        resources = await client.list_resources()
        templates = await client.list_resource_templates()
    return {
        "toolsets": toolsets,
        "tools_list": everything,
        "tools_list_full": await _listed(ALL, full=True),
        "tool_help": {name: mcp.tool_help(name) for name in by_name},
        "resources": sorted(
            (r.model_dump(by_alias=True, mode="json", exclude_none=True) for r in resources.resources),
            key=lambda r: r["uri"],
        ),
        "resource_templates": sorted(
            (t.model_dump(by_alias=True, mode="json", exclude_none=True) for t in templates.resource_templates),
            key=lambda t: t["uriTemplate"],
        ),
        "setup_guide": {fmt: generate_setup_guide(fmt=fmt, mcp_server=mcp) for fmt in ("claude", "cursor", "generic")},
    }


def _dump(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


async def test_the_advertised_tools_match_the_snapshot() -> None:
    current = _dump(await _current())
    if _UPDATE:
        SNAPSHOT.write_text(current, encoding="utf-8")
    recorded = SNAPSHOT.read_text(encoding="utf-8")
    assert current == recorded, "MCP tools/list changed; see the module docstring to regenerate the snapshot"
