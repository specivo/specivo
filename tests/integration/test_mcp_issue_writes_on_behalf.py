"""Issue, comment and wiki writes over MCP by an agent acting for a person (world: ``on_behalf_writes_world``).

The tools reach the services' "on behalf of" guard, authenticated by API key
as a real client is. ``for_priya`` works for a person outside ``home``: an agent reaches
only the projects its person reaches, so every write there answers "not
found", audited, and nothing is stored. ``for_alex`` (for a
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
from specivo.mcp.register.wiki import (
    specivo_create_wiki,
    specivo_delete_wiki,
    specivo_edit_wiki,
    specivo_restore_wiki,
    specivo_update_wiki_metadata,
)
from specivo.services.wiki_service import WikiService
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_writes_world import (
    REFUSED,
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


async def _reload(db: AsyncSession, w: World) -> None:
    """The failed call rolled the shared session back: load the world's rows again."""
    for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
        await db.refresh(row)


async def _hidden(db: AsyncSession, w: World, who: str, tool: Tool, **kwargs: Any) -> str:
    """The issue or project is missing for the agent: its person cannot see it, and the agent follows the person."""
    with pytest.raises(ToolError) as exc:
        await _call(w, who, tool, **kwargs)
    await _reload(db, w)
    message = str(exc.value)
    assert "not found" in message and "Seed" not in message, message
    return message


async def _audited_out_of_reach(db: AsyncSession, w: World) -> None:
    """``home`` is hidden from ``for_priya`` (its person cannot reach it), and every refusal there is audited."""
    rows = await refusals(db, w.user("for_priya"))
    assert rows and {(row.project_id, row.permission, row.details["reason"]) for row in rows} == {
        (w.home.id, None, REFUSED)
    }


async def test_issue_writes_are_refused_for_a_person_outside_the_project(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    issues = await issue_count(db_session, w.home)
    await _hidden(
        db_session, w, "for_priya", specivo_create_issue, project_key=w.home.key, tracker_id=w.tracker.id, subject="X"
    )
    await _hidden(db_session, w, "for_priya", specivo_update_issue, issue_ref=w.seed_key, subject="Changed")
    await _hidden(db_session, w, "for_priya", specivo_move_issue, issue_ref=w.seed_key, target_project_key=w.away.key)
    await _hidden(db_session, w, "for_priya", specivo_move_issue, issue_ref=w.abroad_key, target_project_key=w.home.key)
    await _hidden(db_session, w, "for_priya", specivo_add_comment, issue_ref=w.seed_key, notes="Agent note")
    assert await issue_count(db_session, w.home) == issues
    seed, abroad = await stored_issue(db_session, w.seed_id), await stored_issue(db_session, w.abroad_id)
    assert seed is not None and (seed.subject, seed.project_id) == ("Seed", w.home.id)
    assert abroad is not None and abroad.project_id == w.away.id
    assert await comment_count(db_session, w.seed_id) == 0
    await _audited_out_of_reach(db_session, w)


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
    await _hidden(
        db_session, w, "for_priya", specivo_create_wiki, project_key=w.home.key, title="Agent page", text="Hello"
    )
    await _hidden(
        db_session,
        w,
        "for_priya",
        specivo_edit_wiki,
        project_key=w.home.key,
        slug=w.page_slug,
        search_text="First",
        replace_text="X",
    )
    await _hidden(db_session, w, "for_priya", specivo_delete_wiki, project_key=w.home.key, slug=w.page_slug)
    assert await page_count(db_session, w.home) == pages
    page = await stored_page(db_session, w.page_id)
    assert page.deleted_at is None and page.lock_version == lock
    await _audited_out_of_reach(db_session, w)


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


async def _trashed_and_shelf(db: AsyncSession, w: World) -> tuple[int, str, int, str]:
    """A page in the trash and a live one to move under: their ids and slugs."""
    wiki = WikiService()
    trashed, _content = await wiki.create_page(db, w.home.id, "Bin", "Old", w.user("alex"))
    shelf, _content = await wiki.create_page(db, w.home.id, "Shelf", "Other", w.user("alex"))
    await wiki.delete_page(db, trashed.id, w.user("alex"))
    await db.commit()
    return trashed.id, trashed.slug, shelf.id, shelf.slug


async def test_wiki_metadata_and_restore_are_refused_for_a_person_outside_the_project(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    trashed_id, trashed_slug, _shelf_id, shelf_slug = await _trashed_and_shelf(db_session, w)
    before = await stored_page(db_session, w.page_id)
    state = (before.title, before.parent_id, before.protected, before.lock_version)
    for change in ({"title": "Renamed"}, {"parent_slug": shelf_slug}, {"protected": not before.protected}):
        await _hidden(
            db_session, w, "for_priya", specivo_update_wiki_metadata, project_key=w.home.key, slug=w.page_slug, **change
        )
    page = await stored_page(db_session, w.page_id)
    assert (page.title, page.parent_id, page.protected, page.lock_version) == state
    await _hidden(db_session, w, "for_priya", specivo_restore_wiki, project_key=w.home.key, slug=trashed_slug)
    assert (await stored_page(db_session, trashed_id)).deleted_at is not None
    await _audited_out_of_reach(db_session, w)


@pytest.mark.parametrize("who", ALLOWED)
async def test_wiki_metadata_and_restore_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    trashed_id, trashed_slug, shelf_id, shelf_slug = await _trashed_and_shelf(db_session, w)
    await _call(
        w,
        who,
        specivo_update_wiki_metadata,
        project_key=w.home.key,
        slug=w.page_slug,
        parent_slug=shelf_slug,
        protected=True,
    )
    page = await stored_page(db_session, w.page_id)
    assert (page.parent_id, page.protected) == (shelf_id, True)
    await _call(w, who, specivo_restore_wiki, project_key=w.home.key, slug=trashed_slug)
    assert (await stored_page(db_session, trashed_id)).deleted_at is None
