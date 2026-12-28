"""Who learns of a chat, its messages and its client from the pages and fragments of chats.

The title, a message and the client's name are absent from every page a reader without the chat gets. Names of
clients are not told by id either: a client's name shows only to a reader who sees the project's clients
(``view_issues``) or may open a chat held with it; for anybody else an existing id reads like one nobody has.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.testing.no_ai import AiGuard
from tests.factories.user import UserFactory
from tests.integration.browser_session import browser_headers
from tests.integration.chat_page_world import FIRST, busy_chat, submit, view
from tests.integration.chat_world import TITLE, chat_row, create_chat
from tests.integration.ingest_world import create_source
from tests.integration.meeting_world import World, _role, call, join
from tests.integration.request_world import build_request_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

GROUP = "Harbour group"
CLIENT_NAME = "Zephyr Freight"
ELSEWHERE = "Quartz Lines"
UNKNOWN = "Unknown client"
MISSING_ID = 2_000_000_000


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    """The request world, and ``chats_only``: manages chats and members, but sees no issues, so no clients."""
    world = await build_request_world(db_session, "CPP")
    role = await _role(db_session, "CPP Chats only", ["view_conversations", "manage_conversations"])
    user = UserFactory.build(login="cpp_chats_only", display_name="CPP chats only", status="active")
    db_session.add(user)
    await db_session.flush()
    await join(db_session, user, world.project, role)
    world.users["chats_only"] = user
    await db_session.commit()
    return world


async def _client(client: AsyncClient, world: World, name: str, key: str) -> int:
    body = {"name": name, "projects": [{"key": key}]}
    made = await call(client, world, "admin", "POST", "/api/v1/clients/", json=body)
    assert made.status_code == 201, made.text
    return int(made.json()["id"])


async def _held_with(db: AsyncSession, world: World, number: int, client_id: int) -> None:
    row = await chat_row(db, world, number)
    row.client_id = client_id
    await db.commit()


@pytest.mark.serial
async def test_a_members_chat_is_on_no_page_of_anybody_else(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await busy_chat(client, db_session, world)
    held = await _client(client, world, CLIENT_NAME, world.project.key)
    await _held_with(db_session, world, 1, held)
    tails = (
        "chat/1/",
        "chat/1/?tab=people",
        "chat/1/?tab=members",
        "chat/1/?tab=history",
        "chat/1/?tab=settings",
        "chat/1/?q=gate",
        "chat/1/?at=1",
        "chat/1/messages/",
        "chat/1/messages/?q=gate",
        "chat/1/messages/?numbers=1",
        "chat/1/people/choices/",
        "chat/1/members/choices/",
    )
    for who in ("member", "manager", "chats_only", "issues_only", "other_member", "outsider"):
        for tail in tails:
            answer = await view(client, world, who, tail)
            assert answer.status_code == 404, (who, tail)
            for secret in (GROUP, FIRST, CLIENT_NAME):
                assert secret not in answer.text, (who, tail, secret)
        listed = await view(client, world, who, "?q=harbour")
        assert listed.status_code == (200 if who in ("member", "manager", "chats_only") else 404), who
        for secret in (GROUP, FIRST, CLIENT_NAME):
            assert secret not in listed.text, (who, secret)
        session = await browser_headers(client, world.user(who).login)
        for tail, fields in (
            ("chat/1/people/1/", {"target": "none"}),
            ("chat/1/members/", {"op": "add", "user_id": "1", "lock_version": "1"}),
            ("chat/1/settings/", {"title": "Mine", "lock_version": "1"}),
            ("chat/1/legal-hold/", {"held": "1"}),
        ):
            assert (await submit(client, world, who, tail, session=session, **fields)).status_code == 404, (who, tail)
    inside = await view(client, world, "author", "chat/1/")
    assert GROUP in inside.text and FIRST in inside.text and CLIENT_NAME in inside.text


async def test_the_filter_names_no_client_the_reader_may_not_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    held = await _client(client, world, CLIENT_NAME, world.project.key)
    elsewhere = await _client(client, world, ELSEWHERE, world.other.key)
    await create_chat(client, world)  # a members' chat of the author
    await _held_with(db_session, world, 1, held)

    async def filtered(who: str, client_id: int) -> str:
        page = await view(client, world, who, f"?client={client_id}")
        assert page.status_code == 200
        return page.text.replace(f"client={client_id}", "client=ID").replace(f'value="{client_id}"', 'value="ID"')

    def without_tokens(html: str) -> list[str]:
        return [line for line in html.splitlines() if "csrf" not in line and "nonce" not in line]

    nobody = await filtered("chats_only", MISSING_ID)
    assert UNKNOWN in nobody and 'data-testid="chats-none"' in nobody
    for hidden, name in ((held, CLIENT_NAME), (elsewhere, ELSEWHERE)):
        page = await filtered("chats_only", hidden)
        assert name not in page and without_tokens(page) == without_tokens(nobody)
    assert CLIENT_NAME not in (await view(client, world, "chats_only", "clients/")).text

    assert CLIENT_NAME in await filtered("member", held), "sees the project's clients"
    assert ELSEWHERE not in await filtered("member", elsewhere)
    row = await chat_row(db_session, world, 1)
    row.access = "project"
    await db_session.commit()
    assert CLIENT_NAME in await filtered("chats_only", held), "may open a chat held with it"


async def test_the_settings_form_names_no_client_the_reader_may_not_choose(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    current = await _client(client, world, "Current Client", world.project.key)
    linked = await _client(client, world, CLIENT_NAME, world.project.key)
    elsewhere = await _client(client, world, ELSEWHERE, world.other.key)
    await create_chat(client, world, access="project")
    await _held_with(db_session, world, 1, current)

    async def refused(who: str, client_id: int, days: str = "soon") -> str:
        row = await chat_row(db_session, world, 1)
        page = await submit(
            client,
            world,
            who,
            "chat/1/settings/",
            title=TITLE,
            access="project",
            status="active",
            days=days,
            client_id=client_id,
            lock_version=row.lock_version,
        )
        assert page.status_code == 422, page.text
        return page.text

    for client_id in (linked, elsewhere, MISSING_ID):
        for days in ("soon", ""):  # refused by the form, and by the service
            page = await refused("chats_only", client_id, days)
            assert CLIENT_NAME not in page and ELSEWHERE not in page, (client_id, days)
    assert "Current Client" in await refused("chats_only", current)
    assert CLIENT_NAME in await refused("author", linked)
    assert ELSEWHERE not in await refused("author", elsewhere)


async def test_the_dialog_names_only_bots_that_work_in_the_project(client: AsyncClient, world: World) -> None:
    await create_source(client, world, name="Harbour bot")
    service = await call(
        client,
        world,
        "admin",
        "POST",
        "/api/v1/conversation-sources/",
        json={"kind": "telegram", "name": "Quartz bot", "service_account_id": world.user("agent").id},
    )
    assert service.status_code == 201, service.text
    made = await submit(client, world, "author", "connect/", htmx=True, access="members")
    assert "Harbour bot" in made.text and "Quartz bot" not in made.text
    code = re.search(r"/conversations/(connect/\d+/)", made.text)
    assert code is not None and (await view(client, world, "author", code.group(1))).status_code == 204
    for who in ("chats_only", "manager", "member", "issues_only", "outsider"):
        answer = await view(client, world, who, code.group(1))
        assert answer.status_code in (403, 404) and "Harbour" not in answer.text, who
