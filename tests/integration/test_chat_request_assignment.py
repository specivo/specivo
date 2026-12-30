"""Who a client request is assigned to is told of it: once, in the row the reminders use, while it is theirs."""

from __future__ import annotations

from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.models.notification import Notification, NotificationPreference
from specivo.models.user import User
from specivo.testing.no_ai import AiGuard
from tests.integration.ingest_world import sent
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle
from tests.integration.request_world import (
    act,
    as_now,
    build_request_world,
    configure,
    link_to,
    listed,
    request_row,
    staff_says,
    with_staff,
)
from tests.integration.test_chat_request_reminders import (
    API,
    DUE,
    HOURS,
    TITLE,
    TWICE,
    WORDS,
    _ask,
    _inbox,
    _join,
    _mails,
    _rows,
    _sweep,
    at,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

ONE = "1 client request is assigned to you"


@pytest.fixture
async def world(client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CRA")
    await configure(client, world, working_hours=HOURS)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """``author`` owns the chat; ``member`` and ``participant`` are in it."""
    source = await with_staff(client, db_session, world)
    await _join(db_session, source, world, "member", "participant")
    return source


async def _assign(client: AsyncClient, world: World, request: dict, to: str | None, by: str = "author") -> dict:
    [now] = [r for r in await listed(client, world) if r["id"] == request["id"]]
    done = await act(client, world, by, now, assignee_id=world.user(to).id if to else None)
    assert done.status_code == 200, done.text
    return done.json()


async def _title(client: AsyncClient, world: World, who: str = "member") -> str:
    [item] = (await _inbox(client, world, who))[0]
    return item["title"]


async def test_the_new_assignee_is_told_without_the_message(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _assign(client, world, await _ask(client, world, source), "member")
    assert await _rows(db_session, world) == {"member": ("request_assigned", 1, False)}
    [item], total, of_kind = await _inbox(client, world, "member")
    assert (item["title"], total, of_kind) == (ONE, 1, 1)
    assert (item["reason"], item["subject"]["title"]) == ("request_assigned", TITLE)
    assert WORDS not in str(item) and "Dana" not in str(item)


async def test_two_requests_of_a_chat_share_a_row(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _assign(client, world, await _ask(client, world, source), "member")
    second = await _ask(client, world, source, "m2")
    await _assign(client, world, second, "member")
    assert await _rows(db_session, world) == {"member": ("request_assigned", 2, False)}
    assert await _title(client, world) == "2 client requests are assigned to you"
    # A row that was read is replaced by an unread one about all of them.
    [item] = (await _inbox(client, world, "member"))[0]
    await call(client, world, "member", "POST", f"{API}bulk/", json={"action": "read", "ids": [item["id"]]})
    await _assign(client, world, await _ask(client, world, source, "m3"), "member")
    assert await _rows(db_session, world) == {"member": ("request_assigned", 1, False)}
    assert await _title(client, world) == "3 client requests are assigned to you"


async def test_nobody_is_told_of_what_they_took_themselves(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _assign(client, world, await _ask(client, world, source), "author")
    assert await _rows(db_session, world) == {}


async def test_somebody_else_takes_over(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await _ask(client, world, source)
    await _assign(client, world, request, "member")
    await _assign(client, world, request, "participant")
    assert await _rows(db_session, world) == {
        "member": ("request_assigned", 1, True),
        "participant": ("request_assigned", 1, False),
    }
    assert (await _inbox(client, world, "member"))[1:] == (0, 0)
    assert await _title(client, world) == "No client request waits for you any more"
    await _assign(client, world, request, None)
    assert (await _rows(db_session, world))["participant"][2] is True


async def test_a_reminder_joins_the_row_and_outlives_the_assignment(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await _ask(client, world, source)
    await _assign(client, world, request, "member")
    await _sweep(db_session, DUE)
    assert await _rows(db_session, world) == {"member": ("request_overdue", 2, False)}
    assert await _title(client, world) == "1 client request is overdue"
    await _assign(client, world, await _ask(client, world, source, "m2", DUE), "member")
    assert await _title(client, world) == "1 client request is overdue, 1 more is assigned to you"
    # Overdue already: the new person is told at once, and the reminder of the first one still holds.
    await _assign(client, world, request, "participant")
    rows = await _rows(db_session, world)
    assert (rows["member"][2], rows["participant"]) == (False, ("request_assigned", 1, False))
    assert await _title(client, world) == "1 client request is overdue, 1 more is assigned to you"
    await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(DUE))
    [item] = (await _inbox(client, world, "member"))[0]
    assert (item["title"], item["reason"]) == (ONE, "request_assigned")
    assert (await _rows(db_session, world))["participant"][2] is True


@pytest.mark.parametrize("how", ["answer", "dismiss", "link", "delete"])
async def test_the_row_is_done_when_the_request_is(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, how: str
) -> None:
    request = await _assign(client, world, await _ask(client, world, source), "member")
    if how == "answer":
        await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(DUE))
    elif how == "dismiss":
        assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    elif how == "link":
        issue = await add_issue(db_session, world, "Gate")
        assert (await link_to(client, db_session, world, source, 1, issue.display_key)).status_code == 201
    else:
        await sent(client, world, source, {"type": "delete", "external_id": "m1"})
    assert await _rows(db_session, world) == {"member": ("request_assigned", 1, True)}
    # Nor is anybody told who gets it now: it needs nothing.
    await _assign(client, world, request, "participant")
    assert set(await _rows(db_session, world)) == {"member"}


async def test_an_answered_request_that_needs_an_issue_is_still_theirs(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await configure(client, world, request_requires_issue=True)
    request = await _assign(client, world, await _ask(client, world, source), "member")
    await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(DUE))
    assert await _rows(db_session, world) == {"member": ("request_assigned", 1, False)}
    await _assign(client, world, request, "participant")
    assert (await _rows(db_session, world))["participant"] == ("request_assigned", 1, False)
    await configure(client, world, request_requires_issue=False)
    assert (await _rows(db_session, world))["participant"][2] is True


async def test_a_reopened_request_is_told_of_again(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await _ask(client, world, source)
    assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    await _assign(client, world, request, "member")
    assert await _rows(db_session, world) == {}
    assert (await act(client, world, "author", await as_now(client, world, request), "reopen")).status_code == 200
    assert await _rows(db_session, world) == {"member": ("request_assigned", 1, False)}


async def test_reopening_keeps_a_notice_that_still_holds(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await configure(client, world, request_requires_issue=True)
    request = await _assign(client, world, await _ask(client, world, source), "member")
    await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(DUE))
    assert (await act(client, world, "author", await as_now(client, world, request), "reopen")).status_code == 200
    assert await _rows(db_session, world) == {"member": ("request_assigned", 2, False)}
    assert await _title(client, world) == ONE


async def test_a_change_that_is_refused_tells_nobody(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await _ask(client, world, source)
    outside = await act(client, world, "author", request, assignee_id=world.user("manager").id)
    stale = await act(client, world, "author", request, assignee_id=world.user("member").id, lock_version=99)
    assert (outside.status_code, stale.status_code) == (422, 409)
    assert await _rows(db_session, world) == {}
    assert (await request_row(db_session, request["id"])).assignee_id is None


async def test_an_agent_needs_its_person_in_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """``agent`` works for ``member``, who leaves the chat."""
    chat = await _join(db_session, source, world, "agent", "agent_for_author")
    first, second = await _ask(client, world, source), await _ask(client, world, source, "m2")
    await _assign(client, world, first, "agent_for_author")
    assert await _rows(db_session, world) == {"agent_for_author": ("request_assigned", 1, False)}
    await db_session.execute(
        delete(ConversationMember).where(
            ConversationMember.conversation_id == chat.id, ConversationMember.user_id == world.user("member").id
        )
    )
    await db_session.commit()
    answer = await act(client, world, "author", second, assignee_id=world.user("agent").id)
    assert answer.status_code == 200, answer.text
    assert set(await _rows(db_session, world)) == {"agent_for_author"}


async def test_an_agent_assigns_for_people_who_want_no_agents_news(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """What an agent does is told like any issue it assigns: by the person's choice for agents."""
    await _join(db_session, source, world, "agent_for_author")
    await db_session.execute(
        update(User)
        .where(User.id == world.user("member").id)
        .values(preferences={"notifications": {"agent_activity": "none"}})
    )
    await db_session.commit()
    request = await _ask(client, world, source)
    done = await act(client, world, "agent_for_author", request, assignee_id=world.user("member").id)
    assert done.status_code == 200, done.text
    assert await _rows(db_session, world) == {}


async def test_the_mail(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    for who in ("member", "participant"):
        db_session.add(NotificationPreference(user_id=world.user(who).id, category="direct", in_app=True, email=True))
    await db_session.commit()
    request = await _ask(client, world, source)
    await _assign(client, world, request, "member")
    await _assign(client, world, request, "participant")
    # Only to whom it is assigned by the time it is sent.
    [(to, subject, body, html)] = await _mails(db_session)
    assert to == world.user("participant").email
    assert subject == f"[{world.project.key}] Client requests assigned to you in {TITLE}"
    assert ONE in body and ONE in html and "7731" not in body + html and "Dana" not in body + html
    await _sweep(db_session, DUE)
    [(_to, subject, body, _html)] = await _mails(db_session)
    assert "overdue in" in subject and "1 client request is overdue" in body


async def test_the_managers_come_after_twice_the_time_all_the_same(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _assign(client, world, await _ask(client, world, source), "member")
    await _sweep(db_session, DUE)
    await _sweep(db_session, TWICE)
    assert await _rows(db_session, world) == {
        "member": ("request_overdue", 2, False),
        "author": ("request_escalated", 1, False),
    }


async def test_a_row_names_ids_only(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    request = await _assign(client, world, await _ask(client, world, source), "member")
    data = await db_session.scalar(select(Notification.data).where(Notification.kind == "conversation"))
    assert data is not None and data["assigned"] == [request["id"]] and "requests" not in data
    [event] = data["events"]
    assert datetime.fromisoformat(event["at"]) and event["changes"] == []
