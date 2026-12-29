"""Who learns of a request, and who acts for whom.

The readers who may not open the chat are no administrators: a project member
who is not in it, the project manager (``*``) and a member of another
project. Each list is also read by somebody it is not empty for.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.conversations.models.request import Request
from specivo.models.passage_link import PassageLink
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from tests.integration.ingest_world import conversation_of, sent
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle
from tests.integration.request_world import (
    MINE,
    act,
    build_request_world,
    client_says,
    in_chat,
    link_to,
    listed,
    listing,
    one_request,
    request_row,
    with_staff,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

TITLE, WORDS = "Harbour group", "The gate code is 7731"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_request_world(db_session, "CRP")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


async def _join(db: AsyncSession, world: World, source: dict, *names: str) -> None:
    row = await conversation_of(db, source)
    assert row is not None
    db.add_all(
        ConversationMember(conversation_id=row.id, user_id=world.user(n).id, role="member", origin="person")
        for n in names
    )
    await db.commit()


async def _tries(client: AsyncClient, db: AsyncSession, world: World, source: dict, who: str, request: dict) -> dict:
    """Every write on a request and its messages by *who*."""

    async def post(tail: str, **body: object) -> Response:
        return await call(client, world, who, "POST", await in_chat(db, world, source, tail), json=body)

    new = {"subject": "Mine", "tracker_id": world.tracker_id}
    return {
        "mark": await post("passages/1/request/"),
        "link": await post("passages/1/links/", target="CRP-1"),
        "unlink": await call(client, world, who, "DELETE", await in_chat(db, world, source, "links/1/")),
        "link_request": await act(client, world, who, request, "link", target="CRP-1"),
        "assign": await act(client, world, who, request, assignee_id=world.user(who).id),
        "dismiss": await act(client, world, who, request, "dismiss"),
        "reopen": await act(client, world, who, request, "reopen"),
        "issue": await act(client, world, who, request, "issue", **new),
    }


async def test_a_request_does_not_exist_for_who_may_not_open_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, world, source, "participant")
    request = await one_request(client, world, source, WORDS)
    row = await request_row(db_session, request["id"])
    for who in ("author", "participant"):
        [seen] = await listed(client, world, who)
        assert seen["conversation"]["title"] == TITLE
    # Assigned to them by whatever means: the list of one's own requests asks the chat too.
    for who in ("member", "manager", "other_member"):
        row.assignee_id = world.user(who).id
        await db_session.commit()
        found = await call(client, world, who, "GET", listing(world))
        mine = await call(client, world, who, "GET", MINE)
        if who == "other_member":
            assert found.status_code == 404
        else:
            assert (found.json()["total_count"], found.json()["items"]) == (0, [])
        assert (mine.json()["total_count"], mine.json()["items"]) == (0, [])
        for name, resp in (await _tries(client, db_session, world, source, who, request)).items():
            assert resp.status_code == 404, (who, name)
            assert TITLE not in resp.text and WORDS not in resp.text
        missing = await act(client, world, who, {"id": 999_999, "lock_version": 1}, "dismiss")
        hidden = await act(client, world, who, request, "dismiss")
        assert (missing.status_code, missing.json()) == (404, hidden.json())
        links = await call(client, world, who, "GET", await in_chat(db_session, world, source, "links/"))
        assert links.status_code == 404
    row.assignee_id = world.user("participant").id
    await db_session.commit()
    mine = (await call(client, world, "participant", "GET", MINE)).json()
    assert (mine["total_count"], mine["items"][0]["id"]) == (1, request["id"])
    assert (await listed(client, world))[0]["status"] == "open"


async def test_a_reader_changes_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, world, source, "participant")
    request = await one_request(client, world, source, WORDS)
    tries = await _tries(client, db_session, world, source, "participant", request)
    assert {name: resp.status_code for name, resp in tries.items()} == dict.fromkeys(tries, 403)


async def test_an_issue_the_reader_may_not_see(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, world, source, "participant")
    private = await add_issue(db_session, world, "private", private_by="author")
    await one_request(client, world, source, WORDS)
    assert (await link_to(client, db_session, world, source, 1, private.display_key)).status_code == 201
    [mine], [theirs] = await listed(client, world), await listed(client, world, "participant")
    assert mine["issue"]["title"] == "private subject"
    assert (theirs["status"], theirs["issue"]) == ("linked", None)
    links = await in_chat(db_session, world, source, "links/")
    assert len((await call(client, world, "author", "GET", links)).json()) == 1
    assert (await call(client, world, "participant", "GET", links)).json() == []


async def test_an_assignee_the_reader_may_not_list_is_someone(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Neither the filter nor assigning them again tells who it is."""
    await _join(db_session, world, source, "participant", "outsider")
    request = await one_request(client, world, source, WORDS)
    hidden, listed_one = world.user("outsider").id, world.user("participant").id
    row = await request_row(db_session, request["id"])
    for name in ("Viewer", "Editor", "Bot"):
        role = await db_session.scalar(select(Role).where(Role.name == f"CRP {name}"))
        assert role is not None
        role.users_visibility = USERS_VISIBILITY_MEMBERS
    row.assignee_id = hidden
    await db_session.commit()
    [seen] = await listed(client, world)
    assert seen["assignee"]["id"] is None
    assert await listed(client, world, query=f"?assignee={hidden}") == []
    assert (await act(client, world, "author", seen, assignee_id=hidden)).status_code == 422
    row.assignee_id = listed_one
    await db_session.commit()
    assert len(await listed(client, world, query=f"?assignee={listed_one}")) == 1


# ---------------------------------------------------------------------------
# On behalf of
# ---------------------------------------------------------------------------


async def _journey(client: AsyncClient, db: AsyncSession, world: World, source: dict, who: str) -> tuple[Request, dict]:
    """*who* dismisses one request, marks a message and makes an issue of it: the marked one, and the issue."""
    request = await one_request(client, world, source, WORDS)
    dismissed = await act(client, world, who, request, "dismiss")
    assert dismissed.status_code == 200, dismissed.text
    await sent(client, world, source, client_says("late", 30, thread="3"))
    waiting = next(r for r in await listed(client, world) if r["status"] == "open")
    waiting = (await act(client, world, who, waiting, "dismiss")).json()
    reopened = await act(client, world, who, waiting, "reopen")
    assert reopened.status_code == 200
    made = await act(client, world, who, waiting, "issue", subject="Open the gate", tracker_id=world.tracker_id)
    assert made.status_code == 201, made.text
    return await request_row(db, request["id"]), made.json()


async def _link_of(db: AsyncSession, issue_id: int) -> PassageLink:
    link = await db.scalar(select(PassageLink).where(PassageLink.target_issue_id == issue_id))
    assert link is not None
    return link


async def test_an_agent_for_a_member_acts_and_both_are_recorded(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, world, source, "agent_for_author")
    agent, person = world.user("agent_for_author").id, world.user("author").id
    row, made = await _journey(client, db_session, world, source, "agent_for_author")
    assert row.dismissed_by_id == agent
    link = await _link_of(db_session, made["issue_id"])
    assert (link.origin, link.created_by_id, link.created_on_behalf_of_id) == ("agent", agent, person)
    await sent(client, world, source, {**client_says("s1", 40), "sender": {"external_user_id": "700"}})
    number = max(r["last_number"] for r in await listed(client, world)) + 1
    marked = await call(
        client,
        world,
        "agent_for_author",
        "POST",
        await in_chat(db_session, world, source, f"passages/{number}/request/"),
    )
    assert marked.status_code == 200, marked.text
    body = marked.json()
    assert (body["origin"], body["created_by"]["id"], body["on_behalf_of"]["id"]) == ("agent", agent, person)
    events = list(
        await db_session.scalars(
            select(SecurityAuditLog).where(SecurityAuditLog.event_type.like("conversation_request_%"))
        )
    )
    assert events and {e.user_id for e in events} == {agent}


async def test_a_persons_own_key(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    row, made = await _journey(client, db_session, world, source, "author")
    author = world.user("author").id
    link = await _link_of(db_session, made["issue_id"])
    assert (row.dismissed_by_id, link.created_by_id, link.created_autonomous) == (author, author, False)
    assert link.created_via_api_key_id is not None


async def test_an_agent_for_a_non_member_gets_nothing_though_it_is_a_member(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, world, source, "agent")
    request = await one_request(client, world, source, WORDS)
    assert (await call(client, world, "agent", "GET", listing(world))).json()["total_count"] == 0
    tries = await _tries(client, db_session, world, source, "agent", request)
    assert {name: resp.status_code for name, resp in tries.items()} == dict.fromkeys(tries, 404)
    refused = await db_session.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "on_behalf_of_refused")
    )
    assert {row.permission for row in refused} >= {"manage_conversations", "view_conversations"}
    assert (await listed(client, world))[0]["status"] == "open"


async def test_an_autonomous_agent_works_by_its_own_rights(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, world, source, "agent")
    world.user("agent").works_for_id = None
    await db_session.commit()
    row, made = await _journey(client, db_session, world, source, "agent")
    link = await _link_of(db_session, made["issue_id"])
    assert row.dismissed_by_id == world.user("agent").id
    assert (link.created_autonomous, link.created_on_behalf_of_id) == (True, None)
