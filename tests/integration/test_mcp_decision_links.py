"""Decisions in the MCP read tools: the ``Decisions:`` line, ``specivo_get_links`` from a decision, search scope.

Called through the registered tool functions with non-admin users' own API
keys: ``recorder`` (issues, wiki, decisions), ``reader`` (issues only) and
``outsider`` (no membership).
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.issues import specivo_show_issue
from specivo.mcp.register.knowledge import specivo_decisions
from specivo.mcp.register.links import specivo_get_links
from specivo.mcp.register.search import specivo_search
from specivo.mcp.register.wiki import specivo_read_wiki
from tests.integration.decision_world import PAGE_SLUG, World, build_world
from tests.integration.mcp_meeting_world import call, refused, use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


async def _op(w: World, who: str, op: str, **kwargs: Any) -> str:
    return await call(w, who, specivo_decisions, project_key=w.prefix, op=op, **kwargs)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "DGM")
    await _op(w, "recorder", "create", title="Shorten the token expiry", statement="One hour.", source=w.ref("open"))
    await _op(w, "recorder", "link", number=1, link_type="implemented_by", target_ref=w.ref("open"))
    await _op(w, "recorder", "link", number=1, link_type="documented_in", target_ref=w.page_ref)
    await _op(w, "recorder", "create", title="Hourly tokens", statement="Tokens expire hourly.")
    await _op(w, "recorder", "supersede", number=1, by=2)
    return w


def _line(text: str, prefix: str) -> str:
    found = [line for line in text.splitlines() if line.startswith(prefix)]
    assert len(found) == 1, text
    return found[0]


async def test_show_issue_and_read_wiki_list_the_decisions(world: World) -> None:
    w = world
    one = f"decision:{w.prefix}/1"
    issue = await call(w, "reader", specivo_show_issue, issue_ref=w.ref("open"))
    line = _line(issue, "Decisions:")
    assert line.startswith(f"Decisions: {one} Shorten the token expiry [superseded] (")
    assert "implemented_by" in line
    assert "decided here" in line
    page = await call(w, "recorder", specivo_read_wiki, project_key=w.prefix, slug=PAGE_SLUG)
    assert _line(page, "Decisions:") == f"Decisions: {one} Shorten the token expiry [superseded] (documented_in)"


async def test_get_links_from_a_decision(world: World) -> None:
    w = world
    one, two = f"decision:{w.prefix}/1", f"decision:{w.prefix}/2"
    text = await call(w, "recorder", specivo_get_links, ref=one, format="compact")
    assert f"-decision_link:implemented_by-> {w.ref('open')}" in text
    assert "-decision_link:documented_in-> " in text
    assert f"-decided_in-> {w.ref('open')}" in text
    assert f"{two} " in text and f"-supersedes-> {one}" in text
    # Issues only: the page is absent, with its edge.
    reader = await call(w, "reader", specivo_get_links, ref=one, format="compact")
    assert "documented_in" not in reader
    assert w.page_ref not in reader
    hidden = await refused(w, "outsider", specivo_get_links, ref=one)
    assert "token" not in hidden.lower()


async def test_search_scope_decisions(world: World) -> None:
    w = world
    found = await call(w, "reader", specivo_search, query="token expiry", scope="decisions", mode="keyword")
    assert f"[decision] decision:{w.prefix}/1  —  Shorten the token expiry [superseded]" in found
    issues = await call(w, "reader", specivo_search, query="token expiry", scope="issues", mode="keyword")
    assert "[decision]" not in issues
    outsider = await call(w, "outsider", specivo_search, query="token expiry", scope="decisions", mode="keyword")
    assert "Shorten the token expiry" not in outsider
