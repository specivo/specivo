"""The sidebar's "My client requests": for whoever may see chats in some project, at no cost for the page."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.models.project import EnabledModule
from specivo.services.permission_service import clear_role_cache
from specivo.testing.sql_recorder import recorded_statements
from specivo.web import requests_navigation
from tests.integration.meeting_world import World, _role, join
from tests.integration.request_page_world import get
from tests.integration.request_world import build_request_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ITEM = 'data-testid="sidebar-my-requests"'


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_request_world(db_session, "RSB")


async def _shows(client: AsyncClient, world: World, who: str, url: str = "/projects/") -> bool:
    page = await get(client, world, who, url)
    assert page.status_code == 200, (who, url)
    return ITEM in page.text


async def test_who_may_see_chats_has_the_entry_on_every_page(client: AsyncClient, world: World) -> None:
    key = world.project.key
    for url in ("/projects/", "/calendar/", f"/projects/{key}/", "/my/conversation-requests/"):
        assert await _shows(client, world, "author", url), url
    page = (await get(client, world, "author", "/my/conversation-requests/")).text
    [entry] = [line for line in page.splitlines() if ITEM in line]
    assert 'aria-current="page"' in entry and 'href="/my/conversation-requests/"' in entry
    # An administrator who is in no project sees every chat.
    assert await _shows(client, world, "admin")


async def test_it_does_not_say_whether_there_are_chats(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The same with no chat at all, and for a member no chat is open to: nothing tells of a hidden one."""
    assert await db_session.scalar(select(Conversation.id).where(Conversation.project_id == world.project.id)) is None
    assert await _shows(client, world, "member")


async def test_who_may_not_see_chats_has_none(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    assert not await _shows(client, world, "issues_only")
    assert not await _shows(client, world, "outsider")
    # In every project there is: other tests of the run may have left some.
    await db_session.execute(delete(EnabledModule).where(EnabledModule.name == "conversations"))
    await db_session.commit()
    for who in ("author", "member", "admin"):
        assert not await _shows(client, world, who), who


async def test_one_project_with_chats_is_enough(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    here = (EnabledModule.project_id == world.other.id, EnabledModule.name == "conversations")
    await db_session.execute(delete(EnabledModule).where(*here))
    role = await _role(db_session, "RSB Chats", ["view_conversations"])
    await join(db_session, world.user("issues_only"), world.other, role)
    await db_session.commit()
    clear_role_cache(db_session)
    assert not await _shows(client, world, "issues_only")  # the module is off there
    db_session.add(EnabledModule(project_id=world.other.id, name="conversations"))
    await db_session.commit()
    clear_role_cache(db_session)
    assert await _shows(client, world, "issues_only")


async def test_it_costs_the_page_no_query(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def statements(who: str, url: str) -> int:
        found = []
        for _ in range(3):  # the first one warms the caches of the process
            with recorded_statements(db_session) as seen:
                await get(client, world, who, url)
            found.append(len(seen))
        return min(found)

    pages = ("/projects/", f"/projects/{world.project.key}/issues/", "/calendar/")
    asked = [(who, url) for who in ("author", "member", "issues_only") for url in pages]
    with_entry = {ask: await statements(*ask) for ask in asked}

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(requests_navigation, "load_requests_navigation", nothing)
    assert {ask: await statements(*ask) for ask in asked} == with_entry
