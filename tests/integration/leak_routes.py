"""What the server serves, for the registry checks of the leak suites: every route and every MCP tool.

Not a test module.
"""

from __future__ import annotations

import re

from specivo.mcp import server
from specivo.mcp.toolsets import TOOLSETS
from specivo.testing.routes import iter_api_routes


def normalise(path: str) -> str:
    """A route path with every parameter (and its converter) made neutral."""
    return re.sub(r"\{[^}]*\}", "{}", path)


def served_paths() -> dict[tuple[str, str], str]:
    """Every (method, path as declared) the app serves, with its handler's module (without ``specivo.``)."""
    from specivo.main import app

    out: dict[tuple[str, str], str] = {}
    for route in iter_api_routes(app):
        module = route.original_route.endpoint.__module__.removeprefix("specivo.")
        for method in route.methods:
            if method not in ("HEAD", "OPTIONS"):
                out[(method, route.path)] = module
    return out


def served_routes() -> dict[tuple[str, str], str]:
    """:func:`served_paths` with neutral parameters."""
    return {(method, normalise(path)): module for (method, path), module in served_paths().items()}


async def served_tools() -> dict[str, tuple[str, str]]:
    """Every registered MCP tool: its toolset and the module that defines it."""
    toolset_of = {tool: name for name, tools in TOOLSETS.items() for tool in tools}
    out: dict[str, tuple[str, str]] = {}
    for tool in await server.mcp.list_tools():
        fn = server.mcp._tool_manager.get_tool(tool.name).fn
        out[tool.name] = (toolset_of.get(tool.name, "?"), fn.__module__)
    return out
