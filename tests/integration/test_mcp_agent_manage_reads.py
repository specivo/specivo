"""A project's agent sessions over MCP follow the agent's person (world: ``on_behalf_setup_world``).

``specivo_agent_session(op="list")`` for a project or one of its issues
needs ``manage_project``. Every agent holds it in ``home``; ``dana`` only
reads there, so her agent ``for_dana`` gets the guard's tool error, audited
as ``on_behalf_of_refused`` naming ``manage_project``. ``for_alex`` (for a
member who holds it) and ``loner`` (autonomous) list as before.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.agent_sessions import specivo_agent_session
from specivo.mcp.register.wiki import specivo_restore_wiki
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_setup_world import ALLOWED, Setup, build_setup_world
from tests.integration.on_behalf_writes_world import REFUSED, refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def setup(db_session: AsyncSession) -> Setup:
    return await build_setup_world(db_session, "MMR")


async def _call(s: Setup, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(s.w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


def _targets(s: Setup) -> list[dict[str, str]]:
    return [{"project_key": s.w.home.key}, {"issue_ref": s.w.seed_key}]


async def test_listing_agent_sessions_is_refused_when_the_person_may_not_manage(
    db_session: AsyncSession, setup: Setup
) -> None:
    s = setup
    for target in _targets(s):
        with pytest.raises(ToolError) as exc:
            await _call(s, "for_dana", specivo_agent_session, op="list", **target)
        assert "may not see this" in str(exc.value), (target, str(exc.value))
        for row in (s.w.tracker, s.w.status, s.w.priority, *s.w.projects.values(), *s.w.users.values()):
            await db_session.refresh(row)  # the failed call rolled the shared session back
    rows = await refusals(db_session, s.w.user("for_dana"))
    assert rows
    assert {(r.project_id, r.permission, r.details["reason"]) for r in rows} == {
        (s.w.home.id, "manage_project", REFUSED)
    }


@pytest.mark.parametrize("who", ALLOWED)
async def test_listing_agent_sessions_works_for_an_agent_of_a_manager_and_an_autonomous_one(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s = setup
    for target in _targets(s):
        text = await _call(s, who, specivo_agent_session, op="list", **target)
        assert "session" in text.lower(), (target, text)
    assert await refusals(db_session, s.w.user(who)) == []


async def test_restoring_a_missing_page_is_refused_before_the_trash_is_looked_at(
    db_session: AsyncSession, setup: Setup
) -> None:
    """``dana`` may not delete pages: her agent cannot tell a slug in the trash from a missing one."""
    s = setup
    with pytest.raises(ToolError) as exc:
        await _call(s, "for_dana", specivo_restore_wiki, project_key=s.w.home.key, slug="mmr-no-such-page")
    assert "may not make this change" in str(exc.value), str(exc.value)
    for row in (s.w.tracker, s.w.status, s.w.priority, *s.w.projects.values(), *s.w.users.values()):
        await db_session.refresh(row)
    rows = await refusals(db_session, s.w.user("for_dana"))
    assert rows and {r.permission for r in rows} == {"delete_wiki_pages"}
