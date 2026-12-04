"""The agenda of a series' meeting: standing topics, action items, the previous meeting's issues, the text.

Read through non-admin keys, with parts some readers may not see: a closed
topic and a closed linked issue are left out for everyone; a private issue
is left out for a reader who may not see it (``member``) and for an agent
whose person may not (``agent``, which sees its own private issue, working
for ``member``); an earlier meeting restricted to others is skipped as the
previous meeting, and its id never reaches an action item source. Each
"left out" is paired with a reader who does get the item.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.schemas.meeting_series import AgendaActionItemOut
from specivo.services.meeting_series_agenda import register_action_item_source, unregister_action_item_source
from tests.factories.lookups import StatusFactory
from tests.integration.meeting_world import World, add_issue, build_world, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

FIRST = "2026-11-30T03:00:00Z"
SECOND = "2026-12-07T03:00:00Z"
THIRD = "2026-12-14T03:00:00Z"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSG")


@pytest.fixture
async def action_items() -> AsyncIterator[list[tuple[int, list[int]]]]:
    """A source of action items that records what it was asked: (reader id, meeting ids)."""
    asked: list[tuple[int, list[int]]] = []

    async def source(_session: AsyncSession, meeting_ids: Sequence[int], reader: User) -> list[AgendaActionItemOut]:
        asked.append((reader.id, list(meeting_ids)))
        return [
            AgendaActionItemOut(id=mid, meeting_ref=f"meeting:{mid}", text="Send the minutes") for mid in meeting_ids
        ]

    register_action_item_source(source)
    yield asked
    unregister_action_item_source(source)


async def _close(db: AsyncSession, world: World, issue: Issue) -> None:
    closed = StatusFactory.build(name=f"{world.prefix} Closed", position=9, category="closed")
    db.add(closed)
    await db.flush()
    issue.status_id = closed.id
    await db.commit()


def _ref(world: World, issue: Issue) -> str:
    return f"{world.project.key}-{issue.sequence_number}"


async def _series(client: AsyncClient, world: World, topics: list[str], **fields: object) -> dict:
    body = {
        "name": "Weekly planning",
        "dtstart": "2026-11-30T10:00:00",
        "timezone": "Asia/Bangkok",
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        "topics": topics,
        **fields,
    }
    resp = await call(
        client, world, "manager", "POST", f"/api/v1/projects/{world.project.key}/meeting-series/", json=body
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _materialise(client: AsyncClient, world: World, series_id: int, at: str) -> dict:
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/occurrences/"
    resp = await call(client, world, "manager", "POST", url, json={"occurrence_at": at})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _link(client: AsyncClient, world: World, number: int, issue: Issue) -> None:
    resp = await call(
        client, world, "manager", "POST", f"{world.base}{number}/links/", json={"target": _ref(world, issue)}
    )
    assert resp.status_code == 201, resp.text


async def _agenda(client: AsyncClient, world: World, series_id: int, who: str, at: str = THIRD) -> dict:
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{series_id}/agenda/"
    resp = await call(client, world, who, "GET", url, params={"occurrence_at": at})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _refs(items: list[dict]) -> list[str]:
    return [item["issue_ref"] for item in items]


async def test_agenda_parts_and_what_each_reader_sees(
    client: AsyncClient, world: World, db_session: AsyncSession, action_items: list
) -> None:
    topic = await add_issue(db_session, world, "Topic open")
    topic_closed = await add_issue(db_session, world, "Topic closed")
    topic_private = await add_issue(db_session, world, "Topic private", private_by="manager")
    linked = await add_issue(db_session, world, "Linked open")
    linked_closed = await add_issue(db_session, world, "Linked closed")
    linked_private = await add_issue(db_session, world, "Linked private", private_by="agent")
    await _close(db_session, world, topic_closed)
    linked_closed.status_id = topic_closed.status_id
    linked_private.assigned_to_id = world.user("manager").id  # the manager sees it as its assignee
    await db_session.commit()

    series = await _series(client, world, [_ref(world, i) for i in (topic, topic_closed, topic_private)])
    first = await _materialise(client, world, series["id"], FIRST)
    second = await _materialise(client, world, series["id"], SECOND)
    for issue in (linked, linked_closed, linked_private):
        await _link(client, world, second["number"], issue)

    member = await _agenda(client, world, series["id"], "member")
    assert member["occurrence_at"] == THIRD and member["meeting_ref"] is None
    assert _refs(member["standing_topics"]) == [_ref(world, topic)]
    assert member["previous_meeting_ref"] == second["ref"]
    assert _refs(member["previous_meeting_issues"]) == [_ref(world, linked)]
    assert sorted(item["id"] for item in member["action_items"]) == sorted([first["id"], second["id"]])

    manager = await _agenda(client, world, series["id"], "manager")
    assert _refs(manager["standing_topics"]) == [_ref(world, topic), _ref(world, topic_private)]
    assert _refs(manager["previous_meeting_issues"]) == [_ref(world, linked), _ref(world, linked_private)]

    # The agent sees its own private issue, its person does not: left out.
    agent = await _agenda(client, world, series["id"], "agent")
    assert _refs(agent["previous_meeting_issues"]) == [_ref(world, linked)]
    assert _refs(agent["standing_topics"]) == [_ref(world, topic)]


async def test_previous_meeting_is_the_latest_one_the_reader_may_open_and_not_cancelled(
    client: AsyncClient, world: World, db_session: AsyncSession, action_items: list
) -> None:
    older = await add_issue(db_session, world, "Older")
    newer = await add_issue(db_session, world, "Newer")
    series = await _series(client, world, [])
    first = await _materialise(client, world, series["id"], FIRST)
    second = await _materialise(client, world, series["id"], SECOND)
    await _link(client, world, first["number"], older)
    await _link(client, world, second["number"], newer)
    # The second meeting is restricted to the manager (its author) and the participant.
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        f"{world.base}{second['number']}/",
        json={"lock_version": second["lock_version"], "visibility": "participants"},
    )
    assert resp.status_code == 200, resp.text

    member = await _agenda(client, world, series["id"], "member")
    assert member["previous_meeting_ref"] == first["ref"]
    assert _refs(member["previous_meeting_issues"]) == [_ref(world, older)]
    assert action_items[-1] == (world.user("member").id, [first["id"]])

    manager = await _agenda(client, world, series["id"], "manager")
    assert manager["previous_meeting_ref"] == second["ref"]
    assert _refs(manager["previous_meeting_issues"]) == [_ref(world, newer)]

    # Cancelled: skipped as the previous meeting, still asked for its action items.
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{series['id']}/occurrences/"
    await call(client, world, "manager", "POST", url, json={"occurrence_at": SECOND, "cancel": True})
    manager = await _agenda(client, world, series["id"], "manager")
    assert manager["previous_meeting_ref"] == first["ref"]
    assert action_items[-1] == (world.user("manager").id, [second["id"], first["id"]])


async def test_the_agenda_of_a_materialised_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    topic = await add_issue(db_session, world, "Budget")
    series = await _series(client, world, [_ref(world, topic)])
    await _materialise(client, world, series["id"], FIRST)
    third = await _materialise(client, world, series["id"], THIRD)
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        f"{world.base}{third['number']}/",
        json={"lock_version": third["lock_version"], "agenda": "Review the roadmap"},
    )
    assert resp.status_code == 200
    for agenda in (
        (await call(client, world, "member", "GET", f"{world.base}{third['number']}/agenda/")).json(),
        await _agenda(client, world, series["id"], "member"),
    ):
        assert agenda["meeting_ref"] == third["ref"]
        assert agenda["agenda_text"] == "Review the roadmap"
        assert _refs(agenda["standing_topics"]) == [_ref(world, topic)]
        assert agenda["action_items"] == []


async def test_a_meeting_outside_a_series_has_only_its_text(client: AsyncClient, world: World) -> None:
    body = {"title": "One-off", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok", "agenda": "Hello"}
    meeting = (await call(client, world, "author", "POST", world.base, json=body)).json()
    agenda = (await call(client, world, "member", "GET", f"{world.base}{meeting['number']}/agenda/")).json()
    assert agenda == {
        "series_id": None,
        "occurrence_at": None,
        "meeting_ref": meeting["ref"],
        "agenda_text": "Hello",
        "standing_topics": [],
        "action_items": [],
        "previous_meeting_ref": None,
        "previous_meeting_issues": [],
    }


async def test_series_parts_need_the_series(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    """A reader who opens a meeting of a restricted series, but not the series, gets the meeting's own text only."""
    topic = await add_issue(db_session, world, "Secret topic")
    series = await _series(
        client,
        world,
        [_ref(world, topic)],
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
    )
    meeting = await _materialise(client, world, series["id"], THIRD)
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        f"{world.base}{meeting['number']}/",
        json={"lock_version": meeting["lock_version"], "visibility": "project"},
    )
    assert resp.status_code == 200
    agenda = (await call(client, world, "member", "GET", f"{world.base}{meeting['number']}/agenda/")).json()
    assert agenda["series_id"] is None and agenda["standing_topics"] == []
    allowed = (await call(client, world, "participant", "GET", f"{world.base}{meeting['number']}/agenda/")).json()
    assert _refs(allowed["standing_topics"]) == [_ref(world, topic)]


async def test_a_hidden_meeting_off_the_rule_answers_like_no_meeting(client: AsyncClient, world: World) -> None:
    """A meeting moved off the rule and hidden from the reader gives the same answer as a time with nothing."""
    series = await _series(client, world, [])
    base = f"/api/v1/projects/{world.project.key}/meeting-series/{series['id']}/"
    hidden = await _materialise(client, world, series["id"], SECOND)
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        f"{world.base}{hidden['number']}/",
        json={"lock_version": hidden["lock_version"], "visibility": "participants"},
    )
    assert resp.status_code == 200, resp.text
    series = (await call(client, world, "manager", "GET", base)).json()
    resp = await call(
        client,
        world,
        "manager",
        "PATCH",
        base,
        json={"lock_version": series["lock_version"], "recurrence": {"freq": "weekly", "byday": ["TU"]}},
    )
    assert resp.status_code == 200, resp.text

    held = await call(client, world, "member", "GET", f"{base}agenda/", params={"occurrence_at": SECOND})
    empty = await call(client, world, "member", "GET", f"{base}agenda/", params={"occurrence_at": THIRD})
    assert (held.status_code, held.json()) == (empty.status_code, empty.json())
    assert held.status_code == 422
    allowed = await call(client, world, "manager", "GET", f"{base}agenda/", params={"occurrence_at": SECOND})
    assert allowed.status_code == 200 and allowed.json()["meeting_ref"] == hidden["ref"]
