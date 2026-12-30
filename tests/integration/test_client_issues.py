"""``issues_of``: each way an issue is a client's, read by people who may open different things."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.client import Client
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.services import acting_principal, client_issues
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_world import chat_row, create_chat
from tests.integration.client_world import CLIENTS, both, build_client_world, make_client, of
from tests.integration.meeting_world import World, add_issue, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    world = await build_client_world(db_session, "CLI")
    for name in ("linked", "plain", "rejected"):
        await add_issue(db_session, world, name)
    await add_issue(db_session, world, "private", private_by="author")
    return world


async def _subjects(
    db: AsyncSession, world: World, client_id: int, who: str, project: Project | None = None
) -> set[str]:
    client = await db.get_one(Client, client_id, populate_existing=True)
    clause = await client_issues.issues_of(db, client, project or world.project, world.user(who))
    return set(await db.scalars(select(Issue.subject).where(clause)))


async def _chat_with(
    client: AsyncClient, db: AsyncSession, world: World, client_id: int, issue: str, **fields: object
) -> PassageLink:
    """A chat of the client by ``author``, one of whose passages is linked to *issue*."""
    made = await create_chat(client, world, **fields)
    row = await chat_row(db, world, made["number"])
    row.client_id = client_id
    link = PassageLink(
        conversation_id=row.id,
        excerpt_id=row.id,
        link_type="discussed",
        target_issue_id=world.issues[issue].id,
        origin="person",
        created_by_id=world.user("author").id,
    )
    db.add(link)
    await db.commit()
    return link


async def test_a_linked_issue_is_the_clients_for_those_who_may_open_the_chat(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    other = await make_client(client, world, "Orchard Foods")
    await _chat_with(client, db_session, world, made["id"], "linked", members=["participant"])
    no = await _chat_with(client, db_session, world, made["id"], "rejected", access="project")
    no.rejected_at = func.now()
    await db_session.commit()
    assert await _subjects(db_session, world, made["id"], "participant") == {"linked subject"}
    assert await _subjects(db_session, world, made["id"], "member") == set()
    assert await _subjects(db_session, world, other["id"], "participant") == set()

    await _chat_with(client, db_session, world, made["id"], "plain", access="project")
    assert await _subjects(db_session, world, made["id"], "participant") == {"linked subject", "plain subject"}
    assert await _subjects(db_session, world, made["id"], "member") == {"plain subject"}
    # A chat open to the project does not open the issue.
    await _chat_with(client, db_session, world, made["id"], "private", access="project")
    assert await _subjects(db_session, world, made["id"], "author") == {
        "linked subject",
        "plain subject",
        "private subject",
    }
    assert await _subjects(db_session, world, made["id"], "member") == {"plain subject"}


async def test_an_agent_counts_only_what_its_person_may_open(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    await _chat_with(client, db_session, world, made["id"], "linked", members=["agent"])
    agent, member = world.user("agent"), world.user("member")
    with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=member.id)):
        assert await _subjects(db_session, world, made["id"], "agent") == set()
    with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=agent.id, autonomous=True)):
        assert await _subjects(db_session, world, made["id"], "agent") == {"linked subject"}


async def test_every_issue_of_a_dedicated_project_the_reader_may_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(client, world, "Harbour Lines", projects=of(world, dedicated=True))
    seen = {"linked subject", "plain subject", "rejected subject"}
    assert await _subjects(db_session, world, made["id"], "member") == seen
    assert await _subjects(db_session, world, made["id"], "author") == {*seen, "private subject"}
    assert await _subjects(db_session, world, made["id"], "outsider") == set()


async def test_only_projects_and_chats_the_client_is_linked_to_count(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    fields = {"projects": both(world), "home_project": world.other.key}
    made = await make_client(client, world, "Harbour Lines", who="manager", **fields)
    await _chat_with(client, db_session, world, made["id"], "linked", access="project")
    assert await _subjects(db_session, world, made["id"], "manager") == {"linked subject"}
    assert await _subjects(db_session, world, made["id"], "manager", world.other) == set()
    body = {"projects": [{"key": world.other.key}], "lock_version": made["lock_version"]}
    resp = await call(client, world, "manager", "PUT", f"{CLIENTS}{made['key']}/projects/", json=body)
    assert resp.status_code == 200, resp.text
    assert await _subjects(db_session, world, made["id"], "manager") == set()
