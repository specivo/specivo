"""Every MCP parameter that names an item follows one naming scheme.

The scheme is written next to ``COMMON_PARAMS`` in ``specivo.mcp.tool_help``:
``ref`` for an item of any kind, ``issue_ref`` for an issue, ``other_ref`` for
the second end of a pairing, ``parent_ref`` and ``refs``; ``*_key`` only for a
project or a plain key. A new tool that invents another name fails here.
"""

from __future__ import annotations

import re

import pytest
from mcp import Client

from specivo.mcp.server import mcp
from specivo.mcp.tool_help import KEY_PARAM_NAMES, REF_PARAM_NAMES
from specivo.mcp.toolsets import TOOLSETS, mcp_toolsets_var

pytestmark = pytest.mark.unit

_REF_LIKE = re.compile(r"(^|_)refs?$")
_KEY_LIKE = re.compile(r"(^|_)key$")


async def _parameters() -> list[tuple[str, str]]:
    token = mcp_toolsets_var.set(frozenset(TOOLSETS))
    try:
        async with Client(mcp) as client:
            result = await client.list_tools()
    finally:
        mcp_toolsets_var.reset(token)
    params = [(tool.name, name) for tool in result.tools for name in (tool.input_schema.get("properties") or {})]
    for tool in result.tools:
        for definition, sub in (tool.input_schema.get("$defs") or {}).items():
            params += [(f"{tool.name}.{definition}", name) for name in (sub.get("properties") or {})]
    return params


async def test_ref_parameters_use_the_scheme() -> None:
    odd = [f"{tool}.{name}" for tool, name in await _parameters() if _REF_LIKE.search(name)]
    assert [entry for entry in odd if entry.rsplit(".", 1)[1] not in REF_PARAM_NAMES] == []


async def test_key_parameters_name_a_project_or_a_plain_key() -> None:
    odd = [f"{tool}.{name}" for tool, name in await _parameters() if _KEY_LIKE.search(name)]
    assert [entry for entry in odd if entry.rsplit(".", 1)[1] not in KEY_PARAM_NAMES] == []


async def test_no_parameter_keeps_an_old_item_name() -> None:
    old = {"target_ref", "item_ref", "subject_ref", "issue_to_key", "target", "item", "subject_item"}
    assert [f"{tool}.{name}" for tool, name in await _parameters() if name in old] == []


async def test_pairings_name_their_second_end_other_ref() -> None:
    params = await _parameters()
    for tool in ("specivo_add_relation", "specivo_link", "specivo_link_suggestion", "specivo_link_passage"):
        assert (tool, "other_ref") in params, tool
    assert ("specivo_decisions", "other_ref") in params
    assert ("specivo_metadata", "ref") in params and ("specivo_tag", "ref") in params
    assert ("specivo_dismiss_finding", "ref") in params
