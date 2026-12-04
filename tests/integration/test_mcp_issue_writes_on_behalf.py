"""Issue, comment and wiki writes over MCP by an agent acting for a person (world: ``on_behalf_writes_world``).

The tools reach the services' "on behalf of" guard, authenticated by API key
as a real client is. ``for_priya`` works for a person outside ``home``: every
write there is a tool error and nothing is stored. ``for_alex`` (for a
member) and ``loner`` (autonomous) work as before.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.comments import specivo_add_comment
from specivo.mcp.register.issues import specivo_create_issue, specivo_move_issue, specivo_update_issue
from specivo.mcp.register.wiki import specivo_create_wiki, specivo_delete_wiki, specivo_edit_wiki
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_writes_world import (
    World,
    build_world,
    comment_count,
    issue_count,
    page_count,
    refusals,
    stored_issue,
    stored_page,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]
ALLOWED = ("for_alex", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBM")


async def _call(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _refused(w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    message = str(exc.value)
    assert "may not make this change" in message, message
    return message


async def test_issue_writes_are_refused_for_a_person_outside_the_project(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    issues = await issue_count(db_session, w.home)
    await _refused(w, "for_priya", specivo_create_issue, project_key=w.home.key, tracker_id=w.tracker.id, subject="X")
    message = await _refused(w, "for_priya", specivo_update_issue, issue_ref=w.seed_key, subject="Changed")
    assert "Seed" not in message
    await _refused(w, "for_priya", specivo_move_issue, issue_ref=w.seed_key, target_project_key=w.away.key)
    await _refused(w, "for_priya", specivo_move_issue, issue_ref=w.abroad_key, target_project_key=w.home.key)
    await _refused(w, "for_priya", specivo_add_comment, issue_ref=w.seed_key, notes="Agent note")
    assert await issue_count(db_session, w.home) == issues
    seed, abroad = await stored_issue(db_session, w.seed_id), await stored_issue(db_session, w.abroad_id)
    assert seed is not None and (seed.subject, seed.project_id) == ("Seed", w.home.id)
    assert abroad is not None and abroad.project_id == w.away.id
    assert await comment_count(db_session, w.seed_id) == 0
    permissions = {row.permission for row in await refusals(db_session, w.user("for_priya"))}
    assert permissions == {"add_issues", "edit_issues", "add_issue_notes"}


@pytest.mark.parametrize("who", ALLOWED)
async def test_issue_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    out = await _call(w, who, specivo_create_issue, project_key=w.home.key, tracker_id=w.tracker.id, subject="New")
    assert out.startswith("Created issue"), out
    await _call(w, who, specivo_update_issue, issue_ref=w.seed_key, subject=f"Changed by {who}")
    await _call(w, who, specivo_add_comment, issue_ref=w.seed_key, notes="Agent note")
    await _call(w, who, specivo_move_issue, issue_ref=w.seed_key, target_project_key=w.away.key)
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None
    await _call(w, who, specivo_move_issue, issue_ref=seed.display_key, target_project_key=w.home.key)
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None and (seed.subject, seed.project_id) == (f"Changed by {who}", w.home.id)
    assert await comment_count(db_session, w.seed_id) >= 1


async def test_wiki_writes_are_refused_for_a_person_outside_the_project(db_session: AsyncSession, world: World) -> None:
    w = world
    pages = await page_count(db_session, w.home)
    lock = (await stored_page(db_session, w.page_id)).lock_version
    await _refused(w, "for_priya", specivo_create_wiki, project_key=w.home.key, title="Agent page", text="Hello")
    await _refused(
        w,
        "for_priya",
        specivo_edit_wiki,
        project_key=w.home.key,
        slug=w.page_slug,
        search_text="First",
        replace_text="X",
    )
    await _refused(w, "for_priya", specivo_delete_wiki, project_key=w.home.key, slug=w.page_slug)
    assert await page_count(db_session, w.home) == pages
    page = await stored_page(db_session, w.page_id)
    assert page.deleted_at is None and page.lock_version == lock


@pytest.mark.parametrize("who", ALLOWED)
async def test_wiki_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await _call(w, who, specivo_create_wiki, project_key=w.home.key, title=f"Page {who}", text="Hello")
    await _call(
        w, who, specivo_edit_wiki, project_key=w.home.key, slug=w.page_slug, search_text="First", replace_text="New"
    )
    await _call(w, who, specivo_delete_wiki, project_key=w.home.key, slug=w.page_slug)
    assert (await stored_page(db_session, w.page_id)).deleted_at is not None
