"""MCP issue tools: an agent reads what its person may see, and issue tracking off hides issues from everyone.

World: ``on_behalf_writes_world``, plus an administrator with an API key.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue, specivo_list_issues, specivo_show_issue
from specivo.mcp.register.search import specivo_search
from specivo.models.decision import Decision
from specivo.models.project import EnabledModule
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import AdminUserFactory
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_writes_world import World, build_world, issue_count

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "OBX")
    admin = AdminUserFactory.build(login="obx_admin", status="active")
    db_session.add(admin)
    await db_session.flush()
    _key, raw = await ApiKeyService().create_key(db_session, admin.id, "obx-admin", check_scope_access=False)
    await db_session.commit()
    w.users["admin"], w.keys["admin"] = admin, raw
    return w


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _fails(db: AsyncSession, w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
        await db.refresh(row)
    return str(exc.value)


async def test_an_issue_the_person_cannot_see_is_missing_for_their_agent(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    assert "Seed" in await _call(w, "for_alex", specivo_show_issue, issue_ref=w.seed_key)
    for who in ("for_priya", "for_omar"):
        message = await _fails(db_session, w, who, specivo_show_issue, issue_ref=w.seed_key)
        assert "Seed" not in message.replace(w.seed_key, "")
        found = await _call(w, who, specivo_search, query="Seed", scope="issues")
        assert w.seed_key not in found


async def test_issue_tools_find_nothing_where_issue_tracking_is_off(db_session: AsyncSession, world: World) -> None:
    w = world
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == w.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()
    clear_role_cache(db_session)
    before = await issue_count(db_session, w.home)

    for who in ("admin", "for_alex"):
        await _fails(db_session, w, who, specivo_show_issue, issue_ref=w.seed_key)
        try:
            listed = await _call(w, who, specivo_list_issues, project_key=w.home.key, status="all")
        except ToolError:
            listed = ""
            for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
                await db_session.refresh(row)
        assert w.seed_key not in listed
        assert w.seed_key not in await _call(w, who, specivo_search, query="Seed", scope="issues")
    await _fails(
        db_session, w, "admin", specivo_create_issue, project_key=w.home.key, tracker_id=w.tracker.id, subject="Off"
    )
    assert await issue_count(db_session, w.home) == before
    # The other project keeps its issues.
    assert "Abroad" in await _call(w, "admin", specivo_show_issue, issue_ref=w.abroad_key)


async def test_decisions_the_person_cannot_read_are_missing_from_their_agents_search(
    db_session: AsyncSession, world: World
) -> None:
    """``for_priya`` is a member of private ``home``; ``priya`` is not."""
    w = world
    db_session.add(
        Decision(
            project_id=w.home.id,
            number=1,
            title="Rotate the signing keys",
            statement="Signing keys rotate every quarter.",
            author_id=w.user("alex").id,
        )
    )
    await db_session.commit()
    found = await _call(w, "for_alex", specivo_search, query="signing keys", scope="decisions")
    assert "Rotate the signing keys" in found
    found = await _call(w, "for_priya", specivo_search, query="signing keys", scope="decisions")
    assert "Rotate the signing keys" not in found
