"""An issue made from a request: what is copied, who may, and what is recorded."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.models.client import Client, ClientProject
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import client_issues
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.ingest_world import conversation_of
from tests.integration.meeting_world import World, call, forget_audit_throttle, join
from tests.integration.request_world import act, build_request_world, in_chat, listed, one_request, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

FIRST = "The *gate* is shut since 7731"
SECOND = "# Please open it"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CRI")
    world.project.is_public = False
    await db_session.commit()
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


async def _open_to_project(db: AsyncSession, source: dict) -> None:
    row = await conversation_of(db, source)
    assert row is not None
    await db.execute(update(Conversation).where(Conversation.id == row.id).values(access="project"))
    await db.commit()


async def _description(db: AsyncSession, issue_id: int) -> str:
    return await db.scalar(select(Issue.description).where(Issue.id == issue_id)) or ""


def _new(world: World, **fields: object) -> dict:
    return {"subject": "Open the gate", "tracker_id": world.tracker_id, **fields}


async def test_an_issue_of_a_members_chat_holds_no_words_of_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, FIRST, SECOND)
    made = await act(client, world, "author", request, "issue", **_new(world, description="See the chat."))
    assert made.status_code == 201, made.text
    body = made.json()
    assert (body["quote_copied"], body["request"]["status"], body["request"]["issue"]["ref"]) == (
        False,
        "linked",
        body["issue_ref"],
    )
    assert await _description(db_session, body["issue_id"]) == "See the chat."
    [link] = (await call(client, world, "author", "GET", await in_chat(db_session, world, source, "links/"))).json()
    assert (link["link_type"], link["numbers"], link["origin"]) == ("created_from", [1, 2], "agent")
    # It has an issue: no second one.
    assert (await act(client, world, "author", request, "issue", **_new(world))).status_code == 409
    row = await db_session.scalar(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_request_issue_created")
    )
    assert row is not None and row.details["issue_id"] == body["issue_id"] and "gate" not in str(row.details)


async def test_the_words_are_copied_when_asked_for(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, FIRST, SECOND)
    made = await act(client, world, "author", request, "issue", **_new(world, copy_quote=True))
    assert made.json()["quote_copied"] is True
    text = await _description(db_session, made.json()["issue_id"])
    assert text.splitlines() == ["> The \\*gate\\* is shut since 7731", ">", "> \\# Please open it"]


async def test_the_default_of_a_chat_open_to_the_project(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _open_to_project(db_session, source)
    request = await one_request(client, world, source, FIRST)
    world.project.is_public = True
    await db_session.commit()
    made = await act(client, world, "author", request, "issue", **_new(world))
    assert made.json()["quote_copied"] is False
    world.project.is_public = False
    await db_session.commit()
    links = await in_chat(db_session, world, source, "links/")
    [link] = (await call(client, world, "author", "GET", links)).json()
    assert (await call(client, world, "author", "DELETE", f"{links}{link['id']}/")).status_code == 204
    made = await act(client, world, "author", request, "issue", **_new(world))
    assert made.json()["quote_copied"] is True


async def test_an_issue_of_another_project_gets_no_words_by_default(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _open_to_project(db_session, source)
    world.other.is_public = False
    editor = await db_session.scalar(select(Role).where(Role.name == "CRI Editor"))
    assert editor is not None
    await join(db_session, world.user("author"), world.other, editor)
    await db_session.commit()
    request = await one_request(client, world, source, FIRST)
    assert (await act(client, world, "author", request, "issue", **_new(world, subject="  "))).status_code == 422
    made = await act(client, world, "author", request, "issue", **_new(world, project_key=world.other.key))
    assert (made.status_code, made.json()["quote_copied"]) == (201, False)
    assert made.json()["issue_ref"].startswith(f"{world.other.key}-")


async def test_nothing_is_copied_once_words_of_the_chat_are_hidden(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, FIRST, SECOND)
    url = await in_chat(db_session, world, source, "passages/2/redact/")
    hidden = await client.post(url, json={}, headers=await browser_headers(client, world.user("author").login))
    assert hidden.status_code == 200, hidden.text
    client.cookies.clear()
    made = await act(client, world, "author", request, "issue", **_new(world, copy_quote=True))
    assert (made.status_code, made.json()["quote_copied"]) == (201, False)
    assert await _description(db_session, made.json()["issue_id"]) == ""


async def test_who_may_make_one(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    await _open_to_project(db_session, source)
    request = await one_request(client, world, source, FIRST)
    # Reads the chat, may add no issues.
    assert (await act(client, world, "member", request, "issue", **_new(world))).status_code == 403
    # Adds issues in the other project only.
    assert (await act(client, world, "other_member", request, "issue", **_new(world))).status_code == 404
    count = await db_session.scalar(select(func.count(Issue.id)).where(Issue.project_id == world.project.id))
    assert count == 0
    assert (await listed(client, world))[0]["status"] == "open"


async def test_the_issue_is_among_the_clients(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    row = await conversation_of(db_session, source)
    assert row is not None
    harbour = Client(name="Harbour Lines", key="cri-harbour")
    db_session.add(harbour)
    await db_session.flush()
    db_session.add(ClientProject(client_id=harbour.id, project_id=world.project.id))
    row.client_id = harbour.id
    await db_session.commit()
    request = await one_request(client, world, source, FIRST)
    assert [r["id"] for r in await listed(client, world, query=f"?client={harbour.id}")] == [request["id"]]
    made = (await act(client, world, "author", request, "issue", **_new(world))).json()

    async def theirs(who: str) -> set[int]:
        clause = await client_issues.issues_of(db_session, harbour, world.project, world.user(who))
        return set(await db_session.scalars(select(Issue.id).where(clause)))

    assert await theirs("author") == {made["issue_id"]}
    assert await theirs("member") == set()  # not in the chat


async def test_deleting_the_chat_takes_its_links(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _open_to_project(db_session, source)
    request = await one_request(client, world, source, FIRST)
    made = (await act(client, world, "author", request, "issue", **_new(world))).json()
    linked = select(func.count(PassageLink.id)).where(PassageLink.target_issue_id == made["issue_id"])
    assert await db_session.scalar(linked) == 1
    url = await in_chat(db_session, world, source, "")
    assert (await call(client, world, "deleter", "DELETE", url)).status_code == 204
    assert await db_session.scalar(linked) == 0
    assert await db_session.scalar(select(Issue.id).where(Issue.id == made["issue_id"])) == made["issue_id"]
