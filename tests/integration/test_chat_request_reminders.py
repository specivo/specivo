"""Reminders of requests that wait too long: who is told, when, once, and who never learns of the chat.

Office hours in Bangkok, a gap of four hours. The client writes on Friday
2026-12-04 at 17:00 there: due on Monday at 12:00, twice the gap at 16:00.
The sweep is given its time; nothing depends on today's date.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.conversations.models.source import Source
from specivo.models.notification import Notification, NotificationPreference
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.realtime.events import user_topic
from specivo.services import acting_principal, chat_request_notifications, chat_request_reminders, notification_email
from specivo.services.permission_service import clear_role_cache
from specivo.services.settings_service import SettingsService
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_people_world import CLIENT
from tests.integration.ingest_world import conversation_of, sent
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle
from tests.integration.request_world import (
    act,
    build_request_world,
    client_says,
    configure,
    in_chat,
    link_to,
    listed,
    request_row,
    staff_says,
    with_staff,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

HOURS = {"timezone": "Asia/Bangkok"}
FRIDAY = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
DUE, TWICE = datetime(2026, 12, 7, 5, 0, tzinfo=UTC), datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
A_MINUTE = timedelta(minutes=1)
TITLE, WORDS = "Harbour group", "The gate code is 7731"
API = "/api/v1/notifications/"


@pytest.fixture
async def world(client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CRR")
    await configure(client, world, working_hours=HOURS)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


def at(when: datetime) -> dict:
    return {"occurred_at": when.isoformat()}


async def _ask(client: AsyncClient, world: World, source: dict, name: str = "m1", when: datetime = FRIDAY) -> dict:
    """A client's message in a thread of its own, and the request it opened."""
    await sent(client, world, source, client_says(name, 0, text=WORDS, thread=name) | at(when))
    return max(await listed(client, world), key=lambda r: r["first_number"])


async def _join(db: AsyncSession, source: dict, world: World, *names: str, role: str = "member") -> Conversation:
    chat = await conversation_of(db, source)
    assert chat is not None
    db.add_all(
        ConversationMember(conversation_id=chat.id, user_id=world.user(n).id, role=role, origin="person") for n in names
    )
    await db.commit()
    return chat


async def _sweep(db: AsyncSession, now: datetime) -> int:
    return await chat_request_reminders.sweep(db, now)


async def _rows(db: AsyncSession, world: World) -> dict[str, tuple[str, int, bool]]:
    """Of each person: the reason, the number of events and whether it is done."""
    names = {user.id: name for name, user in world.users.items()}
    rows = await db.scalars(
        select(Notification)
        .where(Notification.kind == "conversation")
        .order_by(Notification.id)
        .execution_options(populate_existing=True)
    )
    found = [(names[r.user_id], (r.reason, r.event_count, r.done_at is not None)) for r in rows]
    assert len(dict(found)) == len(found)  # one row a person
    return dict(found)


async def _inbox(client: AsyncClient, world: World, who: str) -> tuple[list[dict], int, int]:
    """What *who* reads: the rows, the unread count and that of the kind."""
    items = await call(client, world, who, "GET", f"{API}?state=all")
    counts = await call(client, world, who, "GET", f"{API}counts/")
    assert (items.status_code, counts.status_code) == (200, 200)
    return items.json()["items"], counts.json()["total"], counts.json()["by_kind"]["conversation"]


# ---------------------------------------------------------------------------
# When
# ---------------------------------------------------------------------------


async def test_due_on_monday_reminded_once_and_escalated_once(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, source, world, "member", "deleter")
    request = await _ask(client, world, source)
    assert datetime.fromisoformat(request["due_at"]) == DUE

    assert await _sweep(db_session, DUE - A_MINUTE) == 0
    assert await _rows(db_session, world) == {}
    assert await _sweep(db_session, DUE + A_MINUTE) == 1
    # The owner alone: not the members, who come first only without one.
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, False)}
    assert await _sweep(db_session, DUE + 2 * A_MINUTE) == 0
    assert await _sweep(db_session, TWICE - A_MINUTE) == 0
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, False)}

    assert await _sweep(db_session, TWICE) == 1
    # Those who manage conversations and may open the chat; ``manager`` may not, ``member`` manages nothing.
    told = {"author": ("request_escalated", 2, False), "deleter": ("request_escalated", 1, False)}
    assert await _rows(db_session, world) == told
    assert await _sweep(db_session, TWICE + timedelta(days=30)) == 0
    assert await _rows(db_session, world) == told
    # The reminders did not touch the version somebody is about to send.
    row = await request_row(db_session, request["id"])
    assert (row.reminder_level, row.remind_at, row.lock_version) == (2, None, request["lock_version"])


async def test_a_holiday_moves_the_due_time(client: AsyncClient, world: World, source: dict) -> None:
    await configure(client, world, working_hours={**HOURS, "holidays": ["2026-12-07"]})
    request = await _ask(client, world, source)
    assert datetime.fromisoformat(request["due_at"]) == DUE + timedelta(days=1)
    on_it = await _ask(client, world, source, "m2", datetime(2026, 12, 7, 4, 0, tzinfo=UTC))
    assert datetime.fromisoformat(on_it["due_at"]) == datetime(2026, 12, 8, 6, 0, tzinfo=UTC)


async def test_a_reply_before_the_sweep_and_one_after_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _ask(client, world, source)
    await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(DUE))
    assert await _sweep(db_session, TWICE) == 0

    await _ask(client, world, source, "m2")
    await _ask(client, world, source, "m3")
    assert await _sweep(db_session, DUE) == 2
    # Two requests, one row, one event.
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, False)}
    [item], total, of_kind = await _inbox(client, world, "author")
    assert (item["title"], total, of_kind) == ("2 client requests are overdue", 1, 1)
    await sent(client, world, source, staff_says("s2", 0, thread="m2") | at(DUE + A_MINUTE))
    [item], total, _of_kind = await _inbox(client, world, "author")
    assert (item["title"], total) == ("1 client request is overdue", 1)
    await sent(client, world, source, staff_says("s3", 0, thread="m3") | at(DUE + A_MINUTE))
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, True)}
    assert (await _inbox(client, world, "author"))[1:] == (0, 0)
    assert await _sweep(db_session, TWICE) == 0


@pytest.mark.parametrize("how", ["dismiss", "link", "delete"])
async def test_what_else_closes_the_notification(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, how: str
) -> None:
    request = await _ask(client, world, source)
    await _sweep(db_session, DUE)
    [request] = await listed(client, world)
    if how == "dismiss":
        done = await act(client, world, "author", request, "dismiss")
        assert done.status_code == 200, done.text
    elif how == "link":
        issue = await add_issue(db_session, world, "Gate")
        assert (await link_to(client, db_session, world, source, 1, issue.display_key)).status_code == 201
    else:
        await sent(client, world, source, {"type": "delete", "external_id": "m1"})
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, True)}
    assert await _sweep(db_session, TWICE) == 0


async def test_an_answered_request_that_needs_an_issue(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await configure(client, world, request_requires_issue=True)
    await _ask(client, world, source)
    await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(FRIDAY + A_MINUTE))
    issue_due = datetime(2026, 12, 9, 7, 0, tzinfo=UTC)  # 24 working hours: 1 + 9 + 9 + 5
    assert await _sweep(db_session, issue_due - A_MINUTE) == 0
    assert await _sweep(db_session, issue_due) == 1
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, False)}


async def test_after_a_long_stop_there_is_one_notification_and_time_to_act(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    for n in range(5):
        await _ask(client, world, source, f"m{n}", FRIDAY + n * A_MINUTE)
    back = datetime(2026, 12, 16, 3, 0, tzinfo=UTC)
    assert await _sweep(db_session, back) == 5
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, False)}
    assert await _sweep(db_session, back + timedelta(hours=3, minutes=59)) == 0
    assert await _sweep(db_session, back + timedelta(hours=4)) == 5


async def test_requests_that_become_due_later_join_the_row(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """The unread row takes them in; a read one is replaced by an unread one about all of them."""
    for n, name in enumerate(("m1", "m2", "m3")):
        await _ask(client, world, source, name, FRIDAY + n * timedelta(minutes=10))
    await _sweep(db_session, DUE)
    await _sweep(db_session, DUE + timedelta(minutes=10))
    assert await _rows(db_session, world) == {"author": ("request_overdue", 2, False)}
    [item], total, _of_kind = await _inbox(client, world, "author")
    assert (item["title"], total) == ("2 client requests are overdue", 1)
    assert item["subject"]["url"].endswith("?at=1#p1"), "the chat opens at the first of them"
    read = await call(client, world, "author", "POST", f"{API}bulk/", json={"action": "read", "ids": [item["id"]]})
    assert read.json()["updated"] == 1
    await _sweep(db_session, DUE + timedelta(minutes=20))
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, False)}
    [item], total, _of_kind = await _inbox(client, world, "author")
    assert (item["title"], total) == ("3 client requests are overdue", 1)
    for n in (1, 2, 3):
        await sent(client, world, source, staff_says(f"s{n}", 0, thread=f"m{n}") | at(DUE + timedelta(hours=1)))
    assert (await _rows(db_session, world))["author"][2] is True


async def test_an_account_somebody_else_holds_puts_the_reminder_off(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = await _ask(client, world, source)

    async def _held(*_args: object) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(chat_request_notifications, "_lock_people", _held)
        assert await _sweep(db_session, DUE) == 0
    assert (await request_row(db_session, request["id"])).reminder_level == 0
    assert await _sweep(db_session, DUE) == 1


async def test_an_issue_deleted_in_the_database_does_not_remind_at_once(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await _ask(client, world, source)
    issue = await add_issue(db_session, world, "Gate")
    assert (await link_to(client, db_session, world, source, 1, issue.display_key)).status_code == 201
    before = datetime.now(UTC)
    for statement in conversations.forget_statements(conversations.REF_ISSUE, [issue.id]):
        await db_session.execute(statement)
    await db_session.commit()
    row = await request_row(db_session, request["id"])
    assert row.status == "open" and row.remind_at is not None
    assert row.remind_at >= max(row.due_at, before + timedelta(hours=23))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


async def test_the_gap_moves_the_open_requests(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await _ask(client, world, source)
    await configure(client, world, request_gap_hours=1.5)
    # Overdue at once by the new rule, but nobody is told at once.
    before = datetime.now(UTC)
    row = await request_row(db_session, request["id"])
    assert row.due_at == datetime(2026, 12, 7, 2, 30, tzinfo=UTC)
    assert row.remind_at is not None and row.remind_at >= before
    # A setting that has nothing to do with it leaves the plan alone.
    planned = row.remind_at
    await configure(client, world, staff_reaction_answers=True)
    assert (await request_row(db_session, request["id"])).remind_at == planned


async def test_the_instances_time_zone_counts_for_projects_without_one(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await configure(client, world, working_hours={"timezone": None})
    request = await _ask(client, world, source)
    assert datetime.fromisoformat(request["due_at"]) == datetime(2026, 12, 4, 14, 0, tzinfo=UTC)
    await SettingsService().set_many(db_session, {"default_timezone": "Asia/Bangkok"})
    await chat_request_reminders.after_timezone_change(db_session)
    await db_session.commit()
    assert (await request_row(db_session, request["id"])).due_at == DUE


async def test_the_hours_are_checked(client: AsyncClient, world: World) -> None:
    url = f"/api/v1/projects/{world.project.key}/"
    wrong = [
        {"timezone": "Mars/Base"},
        {"weekdays": []},
        {"weekdays": [8]},
        {"start": "18:00", "end": "09:00"},
        {"start": "09:00", "end": "09:30"},
        {"start": "9:00"},
        {"holidays": ["2026-02-30"]},
        {"lunch": "12:00"},
    ]
    for hours in wrong:
        resp = await call(client, world, "manager", "PATCH", url, json={"working_hours": hours})
        assert resp.status_code == 422, hours
    for gap in (0.1, 241):
        assert (await call(client, world, "manager", "PATCH", url, json={"request_gap_hours": gap})).status_code == 422
    assert (await call(client, world, "author", "PATCH", url, json={"working_hours": {}})).status_code == 403
    shown = await configure(
        client, world, working_hours={"weekdays": [7, 1, 1], "holidays": ["2026-12-10", "2026-12-10"]}
    )
    assert shown["working_hours"] == {
        "timezone": None,
        "weekdays": [1, 7],
        "start": "09:00",
        "end": "18:00",
        "holidays": ["2026-12-10"],
    }


# ---------------------------------------------------------------------------
# Who
# ---------------------------------------------------------------------------


async def test_the_assignee_is_told_instead_of_the_owner(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    chat = await _join(db_session, source, world, "member")
    request = await _ask(client, world, source)
    assert (await act(client, world, "author", request, assignee_id=world.user("member").id)).status_code == 200
    await _sweep(db_session, DUE)
    # The row that said it is theirs is about the reminder now.
    assert await _rows(db_session, world) == {"member": ("request_overdue", 2, False)}
    # One who left the chat is passed over.
    other = await _ask(client, world, source, "m2")
    assert (await act(client, world, "author", other, assignee_id=world.user("member").id)).status_code == 200
    left = await db_session.scalar(
        select(ConversationMember).where(
            ConversationMember.conversation_id == chat.id, ConversationMember.user_id == world.user("member").id
        )
    )
    await db_session.delete(left)
    await db_session.commit()
    await _sweep(db_session, DUE)
    assert (await _rows(db_session, world))["author"] == ("request_overdue", 1, False)
    # And what they were told is gone from their inbox, and from its count.
    assert await _inbox(client, world, "member") == ([], 0, 0)


async def test_without_an_owner_the_members_are_told(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    chat = await _join(db_session, source, world, "member", "participant")
    await db_session.execute(
        update(ConversationMember).where(ConversationMember.conversation_id == chat.id).values(role="member")
    )
    await db_session.commit()
    await _ask(client, world, source)
    await _sweep(db_session, DUE)
    assert set(await _rows(db_session, world)) == {"author", "member", "participant"}


async def test_nobody_outside_the_chat_learns_of_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Non-administrators who may not open it: the project manager, another member, somebody of another project."""
    await _ask(client, world, source)
    for now in (DUE, TWICE):
        await _sweep(db_session, now)
    assert set(await _rows(db_session, world)) == {"author"}
    for who in ("manager", "member", "other_member", "admin"):
        assert await _inbox(client, world, who) == ([], 0, 0), who
    [item], total, of_kind = await _inbox(client, world, "author")
    assert (total, of_kind, item["kind"], item["reason"]) == (1, 1, "conversation", "request_escalated")
    assert item["subject"]["title"] == TITLE and item["subject"]["type"] == "conversation"
    assert WORDS not in str(item) and "Dana" not in str(item) and CLIENT not in str(item["title"])
    # Whoever loses the chat loses the row: from the list, each count, and by its id.
    chat = await conversation_of(db_session, source)
    assert chat is not None
    row = await db_session.scalar(select(ConversationMember).where(ConversationMember.conversation_id == chat.id))
    await db_session.delete(row)
    chat.author_id = None
    await db_session.commit()
    assert await _inbox(client, world, "author") == ([], 0, 0)
    assert (await call(client, world, "author", "GET", f"{API}{item['id']}/")).status_code == 404
    bulk = await call(client, world, "author", "POST", f"{API}bulk/", json={"action": "done", "ids": [item["id"]]})
    assert bulk.json()["updated"] == 0


async def test_open_pages_of_former_readers_hear_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _join(db_session, source, world, "member", role="owner")
    await _ask(client, world, source)
    await _sweep(db_session, DUE)
    assert set(await _rows(db_session, world)) == {"author", "member"}
    await db_session.execute(
        delete(ConversationMember).where(
            ConversationMember.conversation_id == chat.id, ConversationMember.user_id == world.user("member").id
        )
    )
    await db_session.commit()
    told: list[tuple[str, ...]] = []
    monkeypatch.setattr(chat_request_notifications, "publish", lambda _session, event: told.append(event.topics))
    await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(DUE))
    assert told == [(user_topic(world.user("author").id),)]
    # The row itself is settled all the same.
    assert {name: done for name, (_reason, _count, done) in (await _rows(db_session, world)).items()} == {
        "author": True,
        "member": True,
    }


async def test_an_agent_needs_its_person_in_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Both agents are in the chat; ``author`` is too, ``member`` is not."""
    chat = await _join(db_session, source, world, "agent", "agent_for_author", role="owner")
    await _ask(client, world, source)
    await _sweep(db_session, DUE)
    assert set(await _rows(db_session, world)) == {"author", "agent_for_author"}
    assert (await _inbox(client, world, "agent_for_author"))[1:] == (1, 1)
    assert await _inbox(client, world, "agent") == ([], 0, 0)
    # A row it got while its person was in the chat is not read or counted afterwards.
    await db_session.execute(
        update(Notification)
        .where(Notification.user_id == world.user("agent_for_author").id)
        .values(user_id=world.user("agent").id)
    )
    await db_session.commit()
    assert await _inbox(client, world, "agent") == ([], 0, 0)
    db_session.add(
        ConversationMember(conversation_id=chat.id, user_id=world.user("member").id, role="member", origin="person")
    )
    await db_session.commit()
    assert (await _inbox(client, world, "agent"))[1:] == (1, 1)


async def test_an_agent_that_works_for_nobody_is_told_as_itself(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _join(db_session, source, world, "agent", role="owner")
    await db_session.execute(update(User).where(User.id == world.user("agent").id).values(works_for_id=None))
    await db_session.commit()
    await _ask(client, world, source)
    await _sweep(db_session, DUE)
    assert set(await _rows(db_session, world)) == {"author", "agent"}
    assert (await _inbox(client, world, "agent"))[1:] == (1, 1)


# ---------------------------------------------------------------------------
# Chats that rest, and the end of one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rests", ["paused", "archived", "source", "module", "closed project"])
async def test_nobody_is_told_while_a_chat_rests(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, rests: str
) -> None:
    await _ask(client, world, source)
    module = (EnabledModule.project_id == world.project.id, EnabledModule.name == "conversations")

    async def switch(on: bool) -> None:
        if rests in ("paused", "archived"):
            await db_session.execute(
                update(Conversation)
                .where(Conversation.source_id == source["id"])
                .values(status="active" if on else rests)
            )
        elif rests == "source":
            await db_session.execute(
                update(Source).where(Source.id == source["id"]).values(status="active" if on else "paused")
            )
        elif rests == "module":
            await db_session.execute(
                update(EnabledModule)
                .where(module[0], module[1] if not on else EnabledModule.name == "off")
                .values(name="conversations" if on else "off")
            )
        else:
            await db_session.execute(
                update(Project).where(Project.id == world.project.id).values(status=1 if on else 5)
            )
        await db_session.commit()
        clear_role_cache(db_session)

    await switch(False)
    assert await _sweep(db_session, TWICE) == 0
    assert await _rows(db_session, world) == {}
    await switch(True)
    assert await _sweep(db_session, TWICE) == 1
    assert await _rows(db_session, world) == {"author": ("request_overdue", 1, False)}


async def test_a_deleted_chat_takes_its_notifications_along(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _ask(client, world, source)
    await _sweep(db_session, DUE)
    url = (await in_chat(db_session, world, source, "")).rstrip("/") + "/"
    gone = await call(client, world, "admin", "DELETE", url)
    assert gone.status_code == 204, gone.text
    about = select(func.count()).select_from(Notification).where(Notification.kind == "conversation")
    assert await db_session.scalar(about) == 0


async def test_one_chat_that_fails_does_not_hold_up_the_others(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    source: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = await _ask(client, world, source)
    write = chat_request_reminders.chat_request_notifications.write

    async def _broken(*_args: object) -> int:
        raise RuntimeError("no luck")

    monkeypatch.setattr(chat_request_reminders.chat_request_notifications, "write", _broken)
    assert await _sweep(db_session, DUE) == 0
    # Neither half happened: the next run does both.
    assert (await request_row(db_session, request["id"])).reminder_level == 0
    monkeypatch.setattr(chat_request_reminders.chat_request_notifications, "write", write)
    assert await _sweep(db_session, DUE) == 1


async def test_the_sweep_is_audited_as_autonomous(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await _ask(client, world, source)
    with acting_principal.autonomous():
        await _sweep(db_session, DUE)
    [event] = await db_session.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_request_reminded")
    )
    assert (event.user_id, event.project_id) == (None, world.project.id)
    assert event.details == {"autonomous": True, "requests": {str(request["id"]): 1}, "notified": 1}
    assert TITLE not in str(event.details)


# ---------------------------------------------------------------------------
# Mail
# ---------------------------------------------------------------------------


async def _mail(db: AsyncSession, world: World, who: str = "author", **channels: bool) -> None:
    db.add(NotificationPreference(user_id=world.user(who).id, category="direct", **channels))
    await db.commit()


async def _mails(db: AsyncSession) -> list[tuple[str, str, str, str]]:
    claim = await notification_email.claim_due(db)
    await db.commit()
    return [(m.to_email, m.payload.title, m.payload.body_text or "", m.payload.body_html or "") for m in claim.outgoing]


async def test_the_mail_names_the_chat_and_no_message(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _mail(db_session, world, in_app=True, email=True)
    await _ask(client, world, source)
    await _sweep(db_session, DUE)
    [(told, mailed)] = await db_session.execute(select(Notification.last_event_at, Notification.email_due_at))
    assert mailed == told  # at once, not after the reader's e-mail delay
    [(to, subject, body, html)] = await _mails(db_session)
    assert to == world.user("author").email and subject == f"[{world.project.key}] Client requests overdue in {TITLE}"
    assert "1 client request is overdue" in body and TITLE in body and TITLE in html
    assert "?at=1#p1" in body and "?at=1#p1" in html
    assert "7731" not in body + html + subject and "Dana" not in body + html + subject
    assert await _mails(db_session) == []


@pytest.mark.parametrize("why", ["left", "answered", "switched off"])
async def test_no_mail_when_it_no_longer_holds(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, why: str
) -> None:
    await _join(db_session, source, world, "member")
    await _mail(db_session, world, "member", in_app=False, email=True)
    request = await _ask(client, world, source)
    assert (await act(client, world, "author", request, assignee_id=world.user("member").id)).status_code == 200
    await db_session.execute(delete(Notification))  # that it is theirs: only the reminder is asked about here
    await db_session.commit()
    await _sweep(db_session, DUE)
    assert set(await _rows(db_session, world)) == {"member"}
    if why == "left":
        chat = await conversation_of(db_session, source)
        assert chat is not None
        member = select(ConversationMember).where(
            ConversationMember.conversation_id == chat.id, ConversationMember.user_id == world.user("member").id
        )
        await db_session.delete(await db_session.scalar(member))
    elif why == "answered":
        await sent(client, world, source, staff_says("s1", 0, thread="m1") | at(DUE))
    else:
        await db_session.execute(
            update(NotificationPreference)
            .where(NotificationPreference.user_id == world.user("member").id)
            .values(email=False)
        )
    await db_session.commit()
    assert await _mails(db_session) == []
