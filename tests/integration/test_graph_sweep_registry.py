"""The sweep's list of reads against the code: a new graph read without a sweep entry fails here.

``test_the_sweep_docstring_lists_every_read`` compares the docstring of ``test_graph_visibility_sweep`` with
``READS``; ``test_every_graph_route_and_tool_has_a_sweep_entry`` compares ``READS`` with the graph routers
(the GET routes of the link graph, glossary, decision, knowledge report, context pack and who-knows modules,
their web pages and partials) and with the MCP tool registry. Routes of other modules that embed graph content
(search with ``expand=1``, the "Decisions" block of the item pages) are in ``EMBEDDED_ROUTES``, checked to exist.
An entry is a read, or an exemption that names its reason.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest

from specivo.mcp.server import mcp
from specivo.mcp.toolsets import TOOLSETS
from specivo.testing.conftest_base import _test_app
from tests.integration import test_graph_visibility_sweep as sweep_module
from tests.integration.graph_sweep_reads import (
    EMBEDDED_ROUTES,
    READS,
    ROUTES_COVERED,
    ROUTES_EXEMPT,
    TOOLS_COVERED,
    TOOLS_EXEMPT,
)

pytestmark = [pytest.mark.integration]


def test_the_sweep_docstring_lists_every_read():
    listed = set(
        re.findall(
            r"``((?:links|who_knows|context_pack|glossary|decisions|knowledge|search|page|partial|mcp)_\w+)``",
            sweep_module.__doc__ or "",
        )
    )
    assert listed == set(READS), f"missing in the docstring: {set(READS) - listed}; not a read: {listed - set(READS)}"
    assert f"({len(READS)})" in (sweep_module.__doc__ or "")


def _get_routes() -> Iterator[tuple[str, str]]:
    """Every GET route the app serves: (handler module, path)."""
    from fastapi.routing import _IncludedRouter

    def walk(routes):
        for route in routes:
            if isinstance(route, _IncludedRouter):
                yield from walk(route.effective_candidates())
            else:
                yield route

    for route in walk(_test_app.routes):
        endpoint = getattr(route, "endpoint", None)
        if endpoint is not None and "GET" in (getattr(route, "methods", None) or ()):
            yield endpoint.__module__, route.path


def _graph_get_routes() -> Iterator[tuple[str, str]]:
    modules = (
        "specivo.api.v1.links",
        "specivo.api.v1.glossary",
        "specivo.api.v1.decisions",
        "specivo.api.v1.knowledge_health",
        "specivo.api.v1.context_pack",
        "specivo.api.v1.who_knows",
        "specivo.api.v1.concepts",
        "specivo.api.v1.link_graph_admin",
        "specivo.api.v1.passage_links",
        "specivo.web.pages.glossary",
        "specivo.web.pages.glossary_actions",
        "specivo.web.pages.decisions",
        "specivo.web.partials.links",
        "specivo.web.partials.context",
        "specivo.web.partials.typed_links",
    )
    for module, path in _get_routes():
        if module in modules:
            yield module, path


def test_every_graph_route_and_tool_has_a_sweep_entry():
    routes = {path for _module, path in _graph_get_routes()}
    assert len(routes) > 30, "the route walk found too few graph routes; has the router layout changed?"
    uncovered = routes - set(ROUTES_COVERED) - set(ROUTES_EXEMPT)
    assert not uncovered, (
        f"graph reads without a sweep entry (add one in graph_sweep_reads, or exempt with a reason): {sorted(uncovered)}"  # noqa: E501
    )
    stale = (set(ROUTES_COVERED) | set(ROUTES_EXEMPT)) - routes
    assert not stale, f"sweep entries for routes that no longer exist: {sorted(stale)}"

    registered = {tool.name for tool in mcp._tool_manager.list_tools()}
    graph_tools = set(TOOLSETS["knowledge"]) | {
        "specivo_get_links",
        "specivo_context_pack",
        "specivo_link",
        "specivo_link_suggestion",
    }
    assert graph_tools <= registered
    missing = graph_tools - set(TOOLS_COVERED) - set(TOOLS_EXEMPT)
    assert not missing, f"graph tools without a sweep entry: {sorted(missing)}"

    served = {path for _module, path in _get_routes()}
    gone = set(EMBEDDED_ROUTES) - served
    assert not gone, f"embedded graph reads for routes that no longer exist: {sorted(gone)}"

    covered = (*ROUTES_COVERED.values(), *EMBEDDED_ROUTES.values(), *TOOLS_COVERED.values())
    named = {name for names in covered for name in names}
    assert named == set(READS), (
        f"reads not tied to a route or tool: {set(READS) - named}; unknown: {named - set(READS)}"
    )
    assert all(ROUTES_EXEMPT.values()) and all(TOOLS_EXEMPT.values()), "every exemption needs its reason"
