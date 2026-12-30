"""The two reports about conversations with clients, read by people who may open different chats.

The day is Friday 2026-12-18, 15:00 in Bangkok, where the project works from
09:00 to 18:00; nothing depends on today's date but the tests of the routes.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Speaker
from specivo.conversations.models.request import Request
from specivo.core.exceptions import ValidationError
from specivo.models.client import Client, ClientProject
from specivo.models.journal import Journal, JournalDetail
from specivo.models.passage_link import PassageLink
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.schemas.conversation_report import ClientActivity, ClientActivityReport
from specivo.services import acting_principal, conversation_reports, project_purge
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.factories.user import UserFactory
from tests.integration.chat_world import add_message, chat_row, create_chat
from tests.integration.client_world import build_client_world, make_client, of
from tests.integration.leak_harness import steady
from tests.integration.leak_world import cookies_of
from tests.integration.meeting_world import World, add_issue, call, join
from tests.sql_plans import recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

NOW = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
DAY, HOUR = timedelta(days=1), timedelta(hours=1)
IN_WINDOW, BEFORE = NOW - 3 * DAY, NOW - 20 * DAY


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    world = await build_client_world(db_session, "CVR")
    world.project.settings = {**(world.project.settings or {}), "working_hours": {"timezone": "Asia/Bangkok"}}
    await db_session.commit()
    return world


async def _chat(
    client: AsyncClient, db: AsyncSession, world: World, made: dict | None, **fields: object
) -> Conversation:
    """A chat of ``author`` with the client *made*."""
    row = await chat_row(db, world, (await create_chat(client, world, **fields))["number"])
    row.client_id = made["id"] if made else None
    await db.commit()
    return row


async def _issue(db: AsyncSession, world: World, name: str, chat: Conversation | None = None, **fields: str) -> int:
    """An issue older than any window, linked from *chat*."""
    issue = await add_issue(db, world, name, **fields)
    issue.created_at = BEFORE
    if chat is not None:
        db.add(
            PassageLink(
                conversation_id=chat.id,
                excerpt_id=chat.id,
                link_type="discussed",
                target_issue_id=issue.id,
                origin="person",
                created_by_id=world.user("author").id,
            )
        )
    await db.commit()
    return issue.id


async def _entry(
    db: AsyncSession,
    world: World,
    name: str,
    at: datetime = IN_WINDOW,
    *,
    field: str = "",
    author: str = "manager",
    **fields: object,
) -> None:
    """A history entry of the issue: a change of *field*, a comment (``notes``), or both."""
    issue = world.issues[name]
    issue.journal_sequence = sequence = (getattr(issue, "journal_sequence", None) or 0) + 1
    entry = Journal(
        issue_id=issue.id,
        project_id=issue.project_id,
        user_id=world.user(author).id,
        sequence=sequence,
        created_at=at,
        **fields,
    )
    db.add(entry)
    await db.flush()
    if field:
        db.add(JournalDetail(journal_id=entry.id, property="attr", prop_key=field, old_value="1", new_value="2"))
    await db.commit()


async def _activity(db: AsyncSession, world: World, who: str = "author", days: int = 14) -> dict[str, ClientActivity]:
    clear_role_cache(db)
    report = await conversation_reports.client_activity(db, world.project, world.user(who), days, NOW)
    assert (report.until, report.since) == (NOW, NOW - days * DAY)
    return {item.client.name: item for item in report.items}


def _numbers(item: ClientActivity) -> tuple[int, int, int, int, int]:
    return item.new_issues, item.status_changes, item.comments, item.client_messages, item.staff_messages


# ---------------------------------------------------------------------------
# Client activity
# ---------------------------------------------------------------------------


async def test_silent_until_somebody_writes(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    harbour = await make_client(client, world, "Harbour Lines")
    quiet = await make_client(client, world, "Orchard Foods")
    chat = await _chat(client, db_session, world, harbour)
    await _chat(client, db_session, world, quiet)
    await _issue(db_session, world, "gate", chat)
    await _issue(db_session, world, "elsewhere")
    for _n in range(3):
        await _entry(db_session, world, "gate", field="status_id")
    await _entry(db_session, world, "gate", BEFORE, field="status_id")
    await _entry(db_session, world, "gate", field="priority_id")
    await _entry(db_session, world, "elsewhere", field="status_id")
    await add_message(db_session, chat, at=BEFORE)

    report = await _activity(db_session, world)
    assert list(report) == ["Harbour Lines", "Orchard Foods"]  # the silent one first
    item = report["Harbour Lines"]
    assert _numbers(item) == (0, 3, 0, 0, 0) and item.silent and not item.no_visible_chat
    # Nothing happened at all: that is no silence.
    assert _numbers(report["Orchard Foods"]) == (0, 0, 0, 0, 0) and not report["Orchard Foods"].silent

    await add_message(db_session, chat, at=IN_WINDOW)
    item = (await _activity(db_session, world))["Harbour Lines"]
    assert _numbers(item) == (0, 3, 0, 1, 0) and not item.silent
    # The first message is in the longer window, and so is the older change.
    assert _numbers((await _activity(db_session, world, days=21))["Harbour Lines"]) == (1, 4, 0, 2, 0)


async def test_who_wrote(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    harbour = await make_client(client, world, "Harbour Lines")
    chat = await _chat(client, db_session, world, harbour)
    for name, who in (("Staff", "member"), ("Former colleague", "outsider"), ("Bot", None), ("Client", None)):
        message = await add_message(db_session, chat, speaker=name, at=IN_WINDOW)
        speaker = await db_session.get_one(Speaker, message.speaker_id)
        speaker.user_id = world.user(who).id if who else None
        speaker.is_bot = name == "Bot"
    gone = await add_message(db_session, chat, speaker="Client", at=IN_WINDOW)
    gone.state = "deleted"
    note = await add_message(db_session, chat, speaker="Client", at=IN_WINDOW)
    note.text_origin = "system"
    await db_session.commit()
    assert _numbers((await _activity(db_session, world))["Harbour Lines"]) == (0, 0, 0, 2, 1)


async def test_only_issues_and_comments_the_reader_may_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await make_client(client, world, "Harbour Lines", projects=of(world, dedicated=True))
    await _issue(db_session, world, "gate")
    await _issue(db_session, world, "secret", private_by="author")
    new = await add_issue(db_session, world, "new")
    new.created_at = IN_WINDOW
    await _entry(db_session, world, "gate", notes="Called them")
    await _entry(db_session, world, "gate", notes="Pays late", is_private=True)
    await _entry(db_session, world, "gate", field="status_id", notes="Done")
    await _entry(db_session, world, "gate", notes="  ", field="priority_id")
    await _entry(db_session, world, "secret", field="status_id")

    seen = {who: _numbers((await _activity(db_session, world, who))["Harbour Lines"]) for who in ("member", "manager")}
    assert seen == {"member": (1, 1, 2, 0, 0), "manager": (1, 2, 3, 0, 0)}
    item = (await _activity(db_session, world, "author"))["Harbour Lines"]
    assert _numbers(item) == (1, 2, 2, 0, 0)
    assert item.silent and item.no_visible_chat and item.last_message_at is None


async def test_a_chat_the_reader_may_not_open(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    harbour = await make_client(client, world, "Harbour Lines")
    both_ways = await make_client(client, world, "Orchard Foods")
    hidden = await _chat(client, db_session, world, harbour, members=["participant"])
    await _issue(db_session, world, "gate", hidden)
    await _entry(db_session, world, "gate", field="status_id")
    secret = await _chat(client, db_session, world, both_ways, members=["participant"])
    shown = await _chat(client, db_session, world, both_ways, access="project")
    for chat in (hidden, secret, secret, shown):
        await add_message(db_session, chat, at=IN_WINDOW)

    inside = await _activity(db_session, world, "participant")
    assert _numbers(inside["Harbour Lines"]) == (0, 1, 0, 1, 0)
    assert _numbers(inside["Orchard Foods"]) == (0, 0, 0, 3, 0)
    outside = await _activity(db_session, world, "member")
    assert _numbers(outside["Orchard Foods"]) == (0, 0, 0, 1, 0) and not outside["Orchard Foods"].no_visible_chat
    assert _numbers(outside["Harbour Lines"]) == (0, 0, 0, 0, 0) and outside["Harbour Lines"].no_visible_chat


async def test_a_client_with_only_hidden_chats_is_listed_like_one_without_any(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Every answer of the report, whole, for a manager outside the chats: with them and once they are gone."""
    now = datetime.now(UTC)  # the routes count back from this moment
    await make_client(client, world, "Anchor Tools")
    await make_client(client, world, "Zenith Print")
    # Between the two by name; its own issues, those of a project worked for one client alone, and one open chat.
    harbour = await make_client(client, world, "Harbour Lines")
    depot = await make_client(client, world, "Depot", projects=of(world, dedicated=True))
    both = await make_client(client, world, "Mixed Goods")
    shown = await _chat(client, db_session, world, both, access="project")
    await add_message(db_session, shown, at=now - 3 * DAY)
    await _issue(db_session, world, "of the open chat", shown)
    hidden = [await _chat(client, db_session, world, made, members=["participant"]) for made in (harbour, depot, both)]
    for chat in hidden:
        await add_message(db_session, chat, at=now - HOUR)
        await _issue(db_session, world, f"gate {chat.id}", chat)
        await _entry(db_session, world, f"gate {chat.id}", now - HOUR, field="status_id")

    async def answers(who: str) -> tuple[str, str, str]:
        clear_role_cache(db_session)
        report = await conversation_reports.client_activity(db_session, world.project, world.user(who), 14, now)
        base = f"/projects/{world.project.key}/reports/client-activity/"
        rest = await call(client, world, who, "GET", f"/api/v1{base}")
        page = await client.get(base, cookies=cookies_of(world.user(who)))
        assert (rest.status_code, page.status_code) == (200, 200)
        return report.model_dump_json(), steady(rest.text), steady(page.text)

    with_chats, inside = await answers("manager"), await answers("participant")
    await db_session.execute(
        update(Conversation).where(Conversation.id.in_([chat.id for chat in hidden])).values(client_id=None)
    )
    await db_session.commit()
    without = await answers("manager")
    assert with_chats == without
    items = ClientActivityReport.model_validate_json(with_chats[0]).items
    # The silent one first: its project's issues changed, whatever was said about them.
    assert [(item.client.name, item.silent, item.no_visible_chat) for item in items] == [
        ("Depot", True, True),
        ("Anchor Tools", False, True),
        ("Harbour Lines", False, True),
        ("Mixed Goods", False, False),
        ("Zenith Print", False, True),
    ]
    assert with_chats[2].count("No chat you can open") == 4
    # The chats do count for who is in them.
    assert inside[0] != with_chats[0] and inside[2].count("No chat you can open") == 2


async def test_chats_of_the_clients_other_projects_count_where_they_are_linked(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    harbour = await make_client(client, world, "Harbour Lines")
    elsewhere = await _chat(client, db_session, world, harbour, access="project")
    elsewhere.project_id = world.other.id
    elsewhere.number = 900
    await db_session.commit()
    await add_message(db_session, elsewhere, at=IN_WINDOW)
    # Not one of its projects: the chat is not the client's there.
    assert (await _activity(db_session, world, "manager"))["Harbour Lines"].no_visible_chat
    db_session.add(ClientProject(client_id=harbour["id"], project_id=world.other.id))
    await db_session.commit()
    assert _numbers((await _activity(db_session, world, "manager"))["Harbour Lines"]) == (0, 0, 0, 1, 0)
    assert (await _activity(db_session, world, "author"))["Harbour Lines"].no_visible_chat


async def test_chats_of_a_project_awaiting_purge_are_the_clients_no_longer(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    harbour = await make_client(client, world, "Harbour Lines")
    elsewhere = await _chat(client, db_session, world, harbour, access="project")
    elsewhere.project_id = world.other.id
    db_session.add(ClientProject(client_id=harbour["id"], project_id=world.other.id))
    await db_session.commit()
    await add_message(db_session, elsewhere, at=IN_WINDOW)
    assert not (await _activity(db_session, world, "manager"))["Harbour Lines"].no_visible_chat

    await project_purge.request_purge(db_session, world.other, world.user("admin"), None)
    await db_session.commit()
    item = (await _activity(db_session, world, "manager"))["Harbour Lines"]
    assert item.no_visible_chat
    assert _numbers(item) == (0, 0, 0, 0, 0)


async def test_archived_clients_are_left_out(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    harbour = await make_client(client, world, "Harbour Lines")
    (await db_session.get_one(Client, harbour["id"])).archived_at = NOW
    await db_session.commit()
    assert await _activity(db_session, world) == {}


async def test_an_agent_gets_its_persons_report(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    """``agent`` is in both chats; ``member``, for whom it works, in one."""
    harbour = await make_client(client, world, "Harbour Lines")
    orchard = await make_client(client, world, "Orchard Foods")
    ours = await _chat(client, db_session, world, harbour, members=["agent", "member"])
    theirs = await _chat(client, db_session, world, orchard, members=["agent"])
    for chat in (ours, theirs):
        await add_message(db_session, chat, at=IN_WINDOW)
        await _request(db_session, chat, NOW - HOUR)
    agent, member = world.user("agent"), world.user("member")
    persons = await _activity(db_session, world, "member")
    assert {name: item.no_visible_chat for name, item in persons.items()} == {
        "Harbour Lines": False,
        "Orchard Foods": True,
    }
    with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=member.id)):
        assert await _activity(db_session, world, "agent") == persons
        assert (await _requests(db_session, world, "agent")).total.open == 1
    with acting_principal.bound(
        acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=world.user("outsider").id)
    ):
        assert all(item.no_visible_chat for item in (await _activity(db_session, world, "agent")).values())
        assert (await _requests(db_session, world, "agent")).total.open == 0
    with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=agent.id, autonomous=True)):
        assert not any(item.no_visible_chat for item in (await _activity(db_session, world, "agent")).values())
        assert (await _requests(db_session, world, "agent")).total.open == 2


async def test_client_activity_counts_only_the_agents_private_notes_its_person_may_read(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await make_client(client, world, "Harbour Lines", projects=of(world, dedicated=True))
    await _issue(db_session, world, "gate")
    agent, person = world.user("agent"), world.user("member")
    await _entry(db_session, world, "gate", author="agent", notes="Public update")
    await _entry(
        db_session,
        world,
        "gate",
        author="agent",
        notes="For current person",
        on_behalf_of_id=person.id,
        is_private=True,
    )
    await _entry(
        db_session,
        world,
        "gate",
        author="agent",
        notes="For previous person",
        on_behalf_of_id=world.user("author").id,
        is_private=True,
    )
    await _entry(db_session, world, "gate", author="agent", notes="Autonomous note", is_private=True)

    async def counts() -> int:
        return (await _activity(db_session, world, "agent"))["Harbour Lines"].comments

    with acting_principal.as_account(agent):
        assert await counts() == 1
    with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=agent.id, autonomous=True)):
        assert await counts() == 4


async def test_many_clients_take_no_more_statements(
    client: AsyncClient, db_session: AsyncSession, world: World, pinned_lookup_cache: None
) -> None:
    viewer = await db_session.scalar(select(Role).where(Role.name == "CVR Viewer"))
    assert viewer is not None

    async def fill(first: int, last: int) -> None:
        rows = [
            Client(name=f"Client {n}", key=f"client-{n}", home_project_id=world.project.id) for n in range(first, last)
        ]
        db_session.add_all(rows)
        await db_session.flush()
        db_session.add_all(ClientProject(client_id=row.id, project_id=world.project.id) for row in rows)
        chats = [
            Conversation(
                kind="chat",
                project_id=world.project.id,
                number=1000 + n,
                title=f"Chat {n}",
                client_id=row.id,
                access="project",
                status="active",
            )
            for n, row in enumerate(rows, start=first)
        ]
        db_session.add_all(chats)
        await db_session.flush()
        for n, chat in enumerate(chats, start=first):
            person = UserFactory.build(login=f"cvr_person_{n}", display_name=f"Person {n}", status="active")
            db_session.add(person)
            await db_session.flush()
            await join(db_session, person, world.project, viewer)
            await _request(db_session, chat, NOW - HOUR, assignee_id=person.id)
            await _issue(db_session, world, f"issue {n}", chat)
            await _entry(db_session, world, f"issue {n}", field="status_id")

    async def statements() -> int:
        clear_role_cache(db_session)
        with recorded(db_session, "") as seen:
            await _activity(db_session, world)
            await _requests(db_session, world)
        return len(seen)

    await fill(0, 2)
    await add_message(db_session, await chat_row(db_session, world, 1000), at=IN_WINDOW)
    few = await statements()
    await fill(2, 200)
    many = await statements()
    items = (await _activity(db_session, world)).values()
    assert len(items) == 200 and all(item.status_changes == 1 for item in items)
    report = await _requests(db_session, world)
    assert len(report.clients) == len(report.assignees) == 200
    assert many <= few <= 45


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


async def _request(db: AsyncSession, chat: Conversation, at: datetime, status: str = "open", **fields: object) -> None:
    waited = fields.pop("waited", None)
    answered = at + waited if isinstance(waited, timedelta) else None
    values: dict[str, object] = {
        "conversation_id": chat.id,
        "project_id": chat.project_id,
        "first_number": 1,
        "last_number": 1,
        "opened_at": at,
        "last_at": at,
        "waiting_since": at,
        "due_at": at + 4 * HOUR,
        "answered_at": answered,
    }
    db.add(Request(status=status, **values | fields))
    await db.commit()


async def _requests(
    db: AsyncSession, world: World, who: str = "author", first: date | None = None, last: date | None = None
) -> conversation_reports.ConversationRequestReport:
    clear_role_cache(db)
    return await conversation_reports.request_report(db, world.project, world.user(who), first, last, NOW)


async def test_the_numbers_of_a_client(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    chat = await _chat(client, db_session, world, await make_client(client, world, "Harbour Lines"))
    other = await _chat(client, db_session, world, None)
    monday = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)  # 10:00 in Bangkok
    await _request(db_session, chat, monday, "answered", waited=HOUR)
    await _request(db_session, chat, monday, "linked", waited=3 * HOUR)
    await _request(db_session, chat, monday, "dismissed")
    # Monday 17:00 to Tuesday 17:00: one hour, then eight. The night is not counted.
    await _request(db_session, chat, monday + 7 * HOUR, "answered", waited=DAY)
    # Thursday 17:00 to Friday 15:00: one hour, then six. Overdue on Friday at 12:00.
    thursday = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    await _request(db_session, chat, thursday, due_at=datetime(2026, 12, 18, 5, 0, tzinfo=UTC))
    await _request(db_session, chat, NOW - HOUR)
    await _request(db_session, other, NOW - HOUR, assignee_id=world.user("member").id)

    report = await _requests(db_session, world)
    assert (report.from_, report.to, report.timezone) == (date(2026, 11, 19), date(2026, 12, 18), "Asia/Bangkok")
    [harbour, nobody] = report.clients
    assert harbour.client is not None and harbour.client.name == "Harbour Lines" and nobody.client is None
    assert (harbour.open, harbour.overdue, harbour.answered, harbour.linked, harbour.dismissed) == (2, 1, 2, 1, 1)
    assert (harbour.oldest_open_hours, harbour.median_answer_hours) == (7.0, 3.0)
    assert (nobody.open, nobody.oldest_open_hours, nobody.median_answer_hours) == (1, 1.0, None)
    assert (report.total.open, report.total.oldest_open_hours, report.total.median_answer_hours) == (3, 7.0, 3.0)
    [unassigned, member] = report.assignees
    assert unassigned.assignee is None and unassigned.open == 2
    assert member.assignee is not None and member.assignee.id == world.user("member").id and member.open == 1


async def test_the_median_of_two_answers(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    chat = await _chat(client, db_session, world, None)
    monday = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)
    await _request(db_session, chat, monday, "answered", waited=HOUR)
    await _request(db_session, chat, monday, "answered", waited=3 * HOUR)
    assert (await _requests(db_session, world)).total.median_answer_hours == 2.0
    # Reopened two hours later, and answered an hour after that.
    await _request(db_session, chat, monday, "answered", waiting_since=monday + 2 * HOUR, answered_at=monday + 3 * HOUR)
    assert (await _requests(db_session, world)).total.median_answer_hours == 1.0


async def test_the_period_is_in_days_of_the_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    chat = await _chat(client, db_session, world, None)
    # 00:30 on the 15th in Bangkok, still the 14th in UTC.
    await _request(db_session, chat, datetime(2026, 12, 14, 17, 30, tzinfo=UTC), "answered", waited=HOUR)
    await _request(db_session, chat, datetime(2026, 12, 10, 3, 0, tzinfo=UTC))  # waits: whatever the period
    for day, answered in ((14, 0), (15, 1), (16, 0)):
        report = await _requests(db_session, world, "author", date(2026, 12, day), date(2026, 12, day))
        assert (report.total.answered, report.total.open) == (answered, 1), day
    for first, last in ((date(2026, 12, 2), date(2026, 12, 1)), (date(2025, 12, 1), date(2026, 12, 2))):
        with pytest.raises(ValidationError):
            await _requests(db_session, world, "author", first, last)
    ahead = await _requests(db_session, world, "author", date(2027, 1, 5))
    assert (ahead.from_, ahead.to) == (date(2027, 1, 5), date(2027, 1, 5))


async def test_an_answered_request_is_overdue_where_an_issue_is_needed(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    chat = await _chat(client, db_session, world, None)
    await _request(db_session, chat, NOW - 60 * DAY, "answered", waited=HOUR)
    assert (await _requests(db_session, world)).clients == []
    world.project.settings = {**world.project.settings, "request_requires_issue": True}
    await db_session.commit()
    total = (await _requests(db_session, world)).total
    assert (total.overdue, total.open, total.answered, total.median_answer_hours) == (1, 0, 0, None)


async def test_requests_of_hidden_chats_are_in_no_number(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    hidden = await _chat(
        client, db_session, world, await make_client(client, world, "Harbour Lines"), members=["participant"]
    )
    shown = await _chat(client, db_session, world, await make_client(client, world, "Orchard Foods"), access="project")
    await _request(db_session, hidden, NOW - 5 * HOUR, assignee_id=world.user("participant").id)
    await _request(db_session, shown, NOW - 2 * HOUR)
    inside, outside = await _requests(db_session, world, "participant"), await _requests(db_session, world, "member")
    assert (inside.total.open, inside.total.oldest_open_hours) == (2, 5.0)
    assert (outside.total.open, outside.total.oldest_open_hours) == (1, 2.0)
    assert [row.client.name for row in outside.clients if row.client] == ["Orchard Foods"]
    assert [row.assignee for row in outside.assignees] == [None]


async def test_a_client_that_left_the_project_is_none(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    left = await make_client(client, world, "Harbour Lines")
    for made in (left, None):
        await _request(db_session, await _chat(client, db_session, world, made), NOW - HOUR)
    await db_session.delete(await db_session.get_one(ClientProject, (left["id"], world.project.id)))
    await db_session.commit()
    [row] = (await _requests(db_session, world)).clients
    assert row.client is None and row.open == 2


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


async def test_the_routes(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    reports = f"/api/v1/projects/{world.project.key}/reports"
    await make_client(client, world, "Harbour Lines")
    activity = await call(client, world, "member", "GET", f"{reports}/client-activity/")
    assert activity.status_code == 200, activity.text
    body = activity.json()
    assert body["days"] == 14 and [i["client"]["name"] for i in body["items"]] == ["Harbour Lines"]
    period = "?from=2026-12-01&to=2026-12-18"
    requests = await call(client, world, "member", "GET", f"{reports}/conversation-requests/{period}")
    assert requests.status_code == 200, requests.text
    body = requests.json()
    assert (body["from"], body["to"], body["timezone"]) == ("2026-12-01", "2026-12-18", "Asia/Bangkok")
    assert body["total"]["open"] == 0 and body["clients"] == body["assignees"] == []

    for query in ("client-activity/?days=0", "client-activity/?days=181", "conversation-requests/?from=0001-01-01"):
        assert (await call(client, world, "member", "GET", f"{reports}/{query}")).status_code == 422, query
    wrong = await call(
        client, world, "member", "GET", f"{reports}/conversation-requests/?from=2026-12-18&to=2026-12-01"
    )
    assert wrong.status_code == 422
    for path in ("client-activity/", "conversation-requests/"):
        for who in ("issues_only", "outsider", "other_member"):
            assert (await call(client, world, who, "GET", f"{reports}/{path}")).status_code == 404, (who, path)
        assert (await call(client, world, None, "GET", f"{reports}/{path}")).status_code == 401
    await db_session.execute(
        delete(EnabledModule).where(
            EnabledModule.project_id == world.project.id, EnabledModule.name == "issue_tracking"
        )
    )
    await db_session.commit()
    clear_role_cache(db_session)
    for path in ("client-activity/", "conversation-requests/"):
        assert (await call(client, world, "author", "GET", f"{reports}/{path}")).status_code == 404
