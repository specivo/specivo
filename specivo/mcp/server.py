"""MCP server -- exposes Specivo tools over MCP protocol.

The server instance lives in ``specivo.mcp.app``; the tools are registered
on it by the per-domain modules in ``specivo.mcp.register``, all imported
here. Import ``mcp`` from this module to get the server with every tool
registered (``specivo.mcp.mount`` serves it over HTTP).
"""

from __future__ import annotations

from specivo.mcp.app import mcp
from specivo.mcp.register import import_all

import_all()

__all__ = ["mcp"]
