"""The agent setup guide and per-tool help, as a tool and as MCP resources."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import mcp
from specivo.mcp.docs import generate_setup_guide
from specivo.mcp.untrusted import UserText


@mcp.resource(
    "specivo://docs/agent-setup",
    name="agent-setup",
    title="Specivo Agent Setup Guide",
    description=("Setup guide for AI agents: key concepts, toolsets, standard workflows and anti-patterns."),
    mime_type="text/markdown",
)
async def agent_setup_resource() -> str:
    """Return the agent setup guide as an MCP resource."""
    return generate_setup_guide(fmt="generic")


def _tool_help_or_error(name: str) -> str:
    """The full help of tool *name*; ``ToolError`` naming the known tools when there is none."""
    text = mcp.tool_help(name.strip())
    if text is None:
        known = ", ".join(sorted(tool.name for tool in mcp._tool_manager.list_tools()))
        raise ToolError(f"Unknown tool '{name}'. Known tools: {known}")
    return text


@mcp.resource(
    "specivo://docs/tools/{name}",
    name="tool-help",
    title="Specivo Tool Help",
    description="Full help of one Specivo MCP tool: its toolset, full description and parameter docs.",
    mime_type="text/markdown",
)
async def tool_help_resource(name: str) -> str:
    """Return the full help of tool *name* as an MCP resource."""
    return _tool_help_or_error(name)


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_setup_guide"],
    summary=(
        "The Specivo agent guide (concepts, toolsets, workflows); read once per session. tool='specivo_x' returns "
        "one tool's full description and parameter docs instead."
    ),
    params={
        "tool": "A tool name: return its full help.",
        "format": "",
    },
)
async def specivo_setup_guide(
    format: Annotated[
        Literal["claude", "cursor", "generic"],
        Field(description="'claude' for CLAUDE.md, 'cursor' for .cursorrules, 'generic' for plain md."),
    ] = "claude",
    tool: Annotated[
        str | None,
        Field(
            description=(
                "A tool name, e.g. 'specivo_create_issue': return that tool's full help (its toolset, full "
                "description and every parameter with type, default and full description) instead of the guide."
            )
        ),
    ] = None,
) -> str:
    """Return the AI agent setup guide for Specivo, or the full help of one tool.

    The guide holds the key concepts, the toolsets, the standard workflows
    as short steps and the anti-patterns; ``format`` changes only its header
    and (for 'claude') adds the connection snippets. Read it once per
    session; do not paste it into always-on instructions: per-tool detail is
    in each tool's full help.

    ``tools/list`` carries short descriptions; pass ``tool=`` for a tool's full
    description and parameter docs (the same text as the resource
    ``specivo://docs/tools/{name}``). It works for tools of every toolset, also
    those this connection does not load. An unknown name is an error listing
    the known tools.
    """
    if tool is not None:
        return _tool_help_or_error(tool)
    return generate_setup_guide(fmt=format)
