"""``specivo_tag`` on issues by an agent acting for a person (world: ``on_behalf_writes_world``).

The tool reaches ``TagService.require_write``, which runs the "on behalf of"
guard: an agent whose person may not edit the issue, or cannot see it, gets
a tool error and no tag changes. An agent for a member and an autonomous
agent work as before; reading tags is not a write.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.tags import specivo_tag
from specivo.models.tag import Tag, TagLink
from specivo.services.tag_service import TagService
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_writes_world import World, build_world, refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "OBG")
    await TagService().add_to_issue(db_session, w.home, w.seed_id, "kept", w.user("alex"))
    await db_session.commit()
    return w


async def _call(w: World, who: str, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await specivo_tag(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _tag_names(db: AsyncSession, issue_id: int) -> list[str]:
    stmt = select(Tag.name).join(TagLink, TagLink.tag_id == Tag.id).where(TagLink.issue_id == issue_id)
    return sorted(await db.scalars(stmt.execution_options(populate_existing=True)))


@pytest.mark.parametrize("who", ["for_priya", "for_dana", "for_omar"])
async def test_tag_writes_are_refused_when_the_person_may_not(db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    # ``priya`` and ``omar`` cannot see ``seed``: it is missing for their agents (reads follow the person).
    hidden = who != "for_dana"
    for op, value in (("add", "new"), ("remove", "kept"), ("set", ["other"])):
        with pytest.raises(ToolError) as exc:
            await _call(w, who, target_ref=w.seed_key, op=op, value=value)
        assert ("not found" if hidden else "may not make this change") in str(exc.value), exc.value
        assert "Seed" not in str(exc.value)
    assert await _tag_names(db_session, w.seed_id) == ["kept"]
    await db_session.refresh(w.user(who))  # the failed calls rolled the shared session back
    if not hidden:
        rows = await refusals(db_session, w.user(who))
        assert rows and rows[0].permission == "edit_issues"


@pytest.mark.parametrize("who", ["for_alex", "loner"])
async def test_tag_writes_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await _call(w, who, target_ref=w.seed_key, op="add", value="new")
    await _call(w, who, target_ref=w.seed_key, op="remove", value="kept")
    assert await _tag_names(db_session, w.seed_id) == ["new"]
    await _call(w, who, target_ref=w.seed_key, op="set", value=["set", "more"])
    assert await _tag_names(db_session, w.seed_id) == ["more", "set"]


async def test_reading_tags_is_not_a_write(world: World) -> None:
    """``dana`` may read the issue: her agent lists its tags."""
    assert "kept" in await _call(world, "for_dana", target_ref=world.seed_key, op="get")
