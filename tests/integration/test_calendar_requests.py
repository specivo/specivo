"""The same request deadlines and visibility in the calendar, both agendas and parsed feeds."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.conversations.models.request import ANSWERED, DISMISSED, ESCALATED, LINKED, Request
from specivo.conversations.services import request_calendar
from specivo.core.app_url import absolute_url
from specivo.core.time_window import TimeWindow
from specivo.mcp.register.agenda import specivo_agenda
from specivo.models.client import Client, ClientProject
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.calendar_service import CalendarService
from specivo.services.conversation_urls import chat_url
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory
from tests.ics_helpers import events, parse
from tests.integration.calendar_html import parse as parse_html
from tests.integration.chat_world import WORDS, add_message, build_chat_world, chat_row, create_chat
from tests.integration.feed_helpers import fetch, make_feed
from tests.integration.mcp_meeting_world import call as mcp_call
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_calendar_world import NOW, frozen_clock, page  # noqa: F401
from tests.integration.meeting_world import World, call, join

pytestmark = pytest.mark.integration
CLIENT_NAME = "Juniper Engineering"
DUE = datetime(2026, 12, 3, 23, 30, tzinfo=UTC)
WINDOW = TimeWindow(since=NOW - timedelta(days=1), until=DUE + timedelta(days=1))
DAYS = {"since": "2026-12-01", "until": "2026-12-06", "kinds": "request"}


@dataclass
class Scenario:
    world: World
    chat: Conversation
    request: Request

    @property
    def scope(self) -> str:
        return f"project:{self.world.project.key}"

    @property
    def calendar(self) -> str:
        return f"/projects/{self.world.project.key}/calendar/?date=2026-12-01&kinds=request"

    @property
    def address(self) -> str:
        """The chat page at the request's first message."""
        return chat_url(self.world.project.key, 1, self.request.first_number)

    async def agenda(self, client: AsyncClient, who: str, scope: str = "me") -> Response:
        return await call(client, self.world, who, "GET", "/api/v1/agenda/", params={**DAYS, "scope": scope})


@pytest.fixture
async def scenario(
    client: AsyncClient,
    db_session: AsyncSession,
    no_ai_instance: AiGuard,
    frozen_clock,  # noqa: F811
) -> Scenario:
    world = await build_chat_world(db_session, "RCL")
    world.user("author").timezone = "Asia/Bangkok"
    world.user("participant").timezone = "UTC"
    customer = Client(key="juniper", name=CLIENT_NAME)
    db_session.add(customer)
    await db_session.flush()
    db_session.add(ClientProject(project_id=world.project.id, client_id=customer.id))
    await db_session.commit()
    await create_chat(client, world, title=WORDS)
    chat = await chat_row(db_session, world, 1)
    chat.client_id = customer.id
    db_session.add_all(
        [
            ConversationMember(conversation_id=chat.id, user_id=world.user(who).id, role=role, origin="person")
            for who, role in (("participant", "owner"), ("agent", "member"), ("agent_for_author", "member"))
        ]
    )
    now = NOW - timedelta(hours=2)
    request = Request(
        conversation_id=chat.id,
        project_id=chat.project_id,
        first_number=7,
        last_number=8,
        opened_at=now,
        last_at=now,
        waiting_since=now,
        due_at=DUE,
        assignee_id=world.user("author").id,
    )
    db_session.add(request)
    await db_session.commit()
    return Scenario(world, chat, request)


def _items(response: Response) -> list[dict]:
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["truncated"] is False
    return data["items"]


@pytest.mark.serial
async def test_agenda_dates_in_each_zone_and_calendar(client: AsyncClient, db_session: AsyncSession, scenario) -> None:
    world = scenario.world
    first = await add_message(db_session, scenario.chat)
    scenario.request.first_number = scenario.request.last_number = first.number
    scenario.request.assignee_id = None  # both owners receive the first reminder
    await db_session.commit()
    for who, day in (("author", "2026-12-04"), ("participant", "2026-12-03")):
        (item,) = _items(await scenario.agenda(client, who))
        assert item["date"] == day
        assert datetime.fromisoformat(item["start_at"]) == DUE
        assert item["all_day"] is False and item["markers"] == []
        assert item["title"] == f"Reply due: {CLIENT_NAME}"
        assert item["ref"] == f"chat:{world.project.key}/1#p{first.number}"
        address = chat_url(world.project.key, 1, first.number)
        assert item["url"] == address and "?at=" in address
        html = await page(client, world.user(who), scenario.calendar)
        assert html.status_code == 200
        assert html.text.count('data-kind="request"') == 1
        assert CLIENT_NAME in html.text and WORDS not in html.text
        (row,) = parse_html(html.text).find_all(data_kind="request")
        assert [node.attrs.get("href") for node in row.iter() if node.tag == "a"] == [address]


@pytest.mark.parametrize("view", ["month", "week"])
async def test_the_grids_show_the_request(client: AsyncClient, scenario, view: str) -> None:
    url = scenario.calendar.replace("?date=", f"?view={view}&date=")
    response = await page(client, scenario.world.user("author"), url)
    assert response.status_code == 200, response.text
    assert 'data-kind="request"' in response.text
    assert CLIENT_NAME in response.text
    rows = parse_html(response.text).find_all(data_kind="request")
    links = {node.attrs.get("href") for row in rows for node in row.iter() if node.tag == "a"}
    assert links == {scenario.address}


@pytest.mark.parametrize("who", ["member", "other_member", "participant"])
async def test_no_item_or_count_for_someone_outside_the_audience(client, db_session, scenario, who) -> None:
    world = scenario.world
    scope = "me" if who == "other_member" else scenario.scope
    agenda = await scenario.agenda(client, who, scope)
    assert _items(agenda) == [] and CLIENT_NAME not in agenda.text
    url = "/calendar/?date=2026-12-01&kinds=request" if who == "other_member" else scenario.calendar
    html = await page(client, world.user(who), url)
    assert html.status_code == 200
    assert CLIENT_NAME not in html.text and 'data-kind="request"' not in html.text
    project = None if who == "other_member" else world.project.key
    _feed, token = await make_feed(db_session, world.user(who), project=project, kinds=["requests"])
    response = await fetch(client, token)
    assert response.status_code == 200
    assert events(parse(response.content)) == [] and CLIENT_NAME not in response.text


async def test_an_ineligible_assignee_falls_back_to_chat_owners(client, db_session, scenario) -> None:
    scenario.request.assignee_id = scenario.world.user("member").id
    await db_session.commit()
    assert len(_items(await scenario.agenda(client, "author", scenario.scope))) == 1
    assert _items(await scenario.agenda(client, "member", scenario.scope)) == []


async def test_when_no_owner_can_open_the_chat_the_other_members_are_responsible(client, db_session, scenario) -> None:
    author = scenario.world.user("author")
    await db_session.execute(delete(ConversationMember).where(ConversationMember.conversation_id == scenario.chat.id))
    db_session.add(
        ConversationMember(conversation_id=scenario.chat.id, user_id=author.id, role="member", origin="person")
    )
    scenario.request.assignee_id = None
    await db_session.commit()
    assert len(_items(await scenario.agenda(client, "author", scenario.scope))) == 1


async def test_request_states_and_overdue_marker(db_session, scenario) -> None:
    reader = scenario.world.user("author")
    variants = [("open", None), (ANSWERED, None), (ANSWERED, 1), (LINKED, 1), (DISMISSED, None)]
    for number, (status, issue_id) in enumerate(variants, start=10):
        db_session.add(
            Request(
                conversation_id=scenario.chat.id,
                project_id=scenario.chat.project_id,
                assignee_id=reader.id,
                first_number=number,
                last_number=number,
                opened_at=NOW,
                last_at=NOW,
                waiting_since=NOW,
                due_at=DUE,
                status=status,
                issue_id=issue_id,
                answered_at=NOW if status == ANSWERED else None,
                remind_at=DUE if status == ANSWERED and issue_id is None else None,
            )
        )
    project = scenario.world.project
    await db_session.commit()
    service = CalendarService()
    for require_issue, count in [(False, 2), (True, 3)]:
        project.settings = {"request_requires_issue": require_issue}
        await db_session.commit()
        result = await service.items(
            db_session, reader, window=WINDOW, kinds=["request"], now=DUE + timedelta(seconds=1)
        )
        assert len(result.items) == count
        assert all([marker.code for marker in item.markers] == ["overdue"] for item in result.items)
        assert result.overdue == []


async def test_only_the_audience_items_use_the_limit(db_session, scenario, monkeypatch) -> None:
    monkeypatch.setattr(request_calendar, "_PAGE_SIZE", 1)
    reader = scenario.world.user("author")
    scenario.request.assignee_id = scenario.world.user("participant").id
    scenario.request.due_at = DUE - timedelta(hours=1)
    db_session.add(
        Request(
            conversation_id=scenario.chat.id,
            project_id=scenario.chat.project_id,
            assignee_id=reader.id,
            first_number=12,
            last_number=12,
            opened_at=NOW,
            last_at=NOW,
            waiting_since=NOW,
            due_at=DUE,
        )
    )
    await db_session.commit()
    result = await CalendarService(limit=1).items(db_session, reader, window=WINDOW, kinds=["request"], now=NOW)
    (item,) = result.items
    assert item.ref == f"chat:{scenario.world.project.key}/1#p12"
    assert result.truncated is False


async def test_feed_uid_survives_due_time_changes_and_disappears_after_an_answer(client, db_session, scenario) -> None:
    author = scenario.world.user("author")
    _feed, token = await make_feed(db_session, author, kinds=["requests"])
    first = await fetch(client, token)
    assert first.status_code == 200
    (event,) = events(parse(first.content))
    uid = event["uid"]
    assert str(uid).startswith("request-")
    assert event.decoded("dtstart") == DUE.astimezone(ZoneInfo(author.timezone))
    assert CLIENT_NAME in str(event["summary"]) and WORDS not in first.text
    assert str(event["url"]) == absolute_url(scenario.address) and scenario.address in str(event["description"])

    scenario.request.due_at = DUE + timedelta(minutes=45)
    await db_session.commit()
    changed = await fetch(client, token, **{"If-None-Match": first.headers["etag"]})
    assert changed.status_code == 200
    (moved,) = events(parse(changed.content))
    assert moved["uid"] == uid
    assert moved.decoded("dtstart") == scenario.request.due_at

    scenario.request.status = ANSWERED
    scenario.request.answered_at = NOW
    await db_session.commit()
    done = await fetch(client, token, **{"If-None-Match": changed.headers["etag"]})
    assert done.status_code == 200
    assert events(parse(done.content)) == [] and CLIENT_NAME not in done.text


@pytest.mark.parametrize("remind_at,level", [(DUE, 0), (None, ESCALATED)])
async def test_only_answered_requests_that_still_need_an_issue_appear(
    client, db_session, scenario, remind_at, level
) -> None:
    world = scenario.world
    reader = world.user("author")
    world.project.settings = {"request_requires_issue": True}
    current = scenario.request
    current.status = ANSWERED
    current.answered_at = NOW
    current.remind_at = remind_at
    current.reminder_level = level
    old = NOW - timedelta(days=367)
    db_session.add(
        Request(
            conversation_id=scenario.chat.id,
            project_id=world.project.id,
            assignee_id=reader.id,
            first_number=9,
            last_number=9,
            opened_at=old,
            last_at=old,
            waiting_since=old,
            answered_at=old,
            due_at=DUE,
            status=ANSWERED,
        )
    )
    await db_session.commit()

    (item,) = _items(await scenario.agenda(client, "author"))
    assert item["ref"].endswith("#p7")
    assert item["title"] == f"Issue due: {CLIENT_NAME}"
    html = await page(client, reader, scenario.calendar)
    assert html.status_code == 200
    assert html.text.count('data-kind="request"') == 1
    assert f"Issue due: {CLIENT_NAME}" in html.text
    _feed, token = await make_feed(db_session, reader, kinds=["requests"])
    response = await fetch(client, token)
    assert response.status_code == 200
    (event,) = events(parse(response.content))
    assert f"Issue due: {CLIENT_NAME}" in str(event["summary"])


async def test_first_reminder_audience_queries_do_not_grow_with_projects(db_session, scenario) -> None:
    reader = scenario.world.user("author")
    scenario.request.assignee_id = None
    await db_session.commit()
    clear_role_cache(db_session)
    with recorded_statements(db_session) as one:
        result = await CalendarService().items(db_session, reader, window=WINDOW, kinds=["request"], now=NOW)
    assert len(result.items) == 1

    role = await db_session.scalar(select(Role).where(Role.name == "RCL Editor"))
    assert role is not None
    for index in range(5):
        project = ProjectFactory.build(key=f"RCB{index}")
        db_session.add(project)
        await db_session.flush()
        db_session.add(EnabledModule(project_id=project.id, name="conversations"))
        await join(db_session, reader, project, role)
        chat = Conversation(project_id=project.id, kind="chat", number=1, author_id=reader.id, access="members")
        db_session.add(chat)
        await db_session.flush()
        db_session.add(ConversationMember(conversation_id=chat.id, user_id=reader.id, role="owner", origin="person"))
        db_session.add(
            Request(
                conversation_id=chat.id,
                project_id=project.id,
                first_number=1,
                last_number=1,
                opened_at=NOW,
                last_at=NOW,
                waiting_since=NOW,
                due_at=DUE,
            )
        )
    await db_session.commit()
    clear_role_cache(db_session)
    with recorded_statements(db_session) as many:
        result = await CalendarService().items(db_session, reader, window=WINDOW, kinds=["request"], now=NOW)
    assert len(result.items) == 6
    assert len(many) == len(one)


@pytest.mark.parametrize("removed", ["setting", "chat", "project", "access"])
async def test_a_deadline_disappears_from_every_surface_after_a_change(client, db_session, scenario, removed) -> None:
    world = scenario.world
    participant = world.user("participant")
    scenario.request.assignee_id = participant.id
    await db_session.commit()
    _feed, token = await make_feed(db_session, participant, kinds=["requests"])
    before = await fetch(client, token)
    assert len(events(parse(before.content))) == 1

    if removed == "setting":
        url = f"/api/v1/projects/{world.project.key}/"
        patch = await call(client, world, "admin", "PATCH", url, json={"requests_on_calendar": False})
        assert patch.status_code == 200 and patch.json()["requests_on_calendar"] is False, patch.text
    elif removed == "chat":
        await db_session.delete(scenario.chat)
    elif removed == "project":
        world.project.deleting_at = NOW
    else:
        await db_session.execute(
            delete(ConversationMember).where(
                ConversationMember.conversation_id == scenario.chat.id, ConversationMember.user_id == participant.id
            )
        )
    await db_session.commit()

    assert _items(await scenario.agenda(client, "participant")) == []
    html = await page(client, participant, "/calendar/?date=2026-12-01&kinds=request")
    assert html.status_code == 200
    assert CLIENT_NAME not in html.text and 'data-kind="request"' not in html.text
    after = await fetch(client, token, **{"If-None-Match": before.headers["etag"]})
    assert after.status_code == 200
    assert not events(parse(after.content)) and CLIENT_NAME not in after.text


@pytest.mark.serial
@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_agenda_mcp_in_a_persons_key_an_agent_and_an_autonomous_account(db_session, scenario) -> None:
    world = scenario.world
    bot = ServiceAccountFactory.build()
    db_session.add(bot)
    await db_session.flush()
    editor = await db_session.scalar(select(Role).where(Role.name == "RCL Editor"))
    assert editor is not None
    await join(db_session, bot, world.project, editor)
    db_session.add(ConversationMember(conversation_id=scenario.chat.id, user_id=bot.id, role="member", origin="person"))
    _key, world.keys["free"] = await ApiKeyService().create_key(db_session, bot.id, "Calendar reader")
    await db_session.commit()
    for actor, expected in (("author", 1), ("agent_for_author", 1), ("agent", 0), ("free", 0)):
        result = await mcp_call(world, actor, specivo_agenda, **DAYS, scope=scenario.scope, format="json")
        assert len(json.loads(result)["items"]) == expected
        assert (CLIENT_NAME in result) == bool(expected)
        assert all(item["url"] == scenario.address for item in json.loads(result)["items"])
    scenario.request.assignee_id = world.user("agent_for_author").id
    await db_session.commit()
    result = await mcp_call(world, "agent_for_author", specivo_agenda, **DAYS, format="json")
    assert len(json.loads(result)["items"]) == 1 and CLIENT_NAME in result
    scenario.request.assignee_id = bot.id
    await db_session.commit()
    result = await mcp_call(world, "free", specivo_agenda, **DAYS, format="json")
    assert len(json.loads(result)["items"]) == 1 and CLIENT_NAME in result
