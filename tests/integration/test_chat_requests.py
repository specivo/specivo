"""Requests of a chat over REST: what messages make of them, and what people do with them.

The sequences of messages themselves are in ``tests/unit/test_request_bursts.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.issue_service import IssueService
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_people_world import STAFF
from tests.integration.ingest_world import START, connect, sent
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle
from tests.integration.request_world import (
    MINE,
    act,
    build_request_world,
    client_says,
    configure,
    in_chat,
    link_to,
    listed,
    one_request,
    request_row,
    says,
    spans,
    staff_says,
    with_staff,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    """The whole journey runs with no AI configured, and any call to one fails the test."""
    await forget_audit_throttle()
    return await build_request_world(db_session, "CRQ")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


async def _events(db: AsyncSession) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type.like("conversation_request_%"))
        .order_by(SecurityAuditLog.id)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


async def test_three_messages_of_a_client_are_one_request(client: AsyncClient, world: World, source: dict) -> None:
    for i in (1, 2, 3):
        await sent(client, world, source, client_says(f"m{i}", i, text="The gate is shut"))
    [request] = await listed(client, world)
    assert (request["first_number"], request["last_number"], request["status"]) == (1, 3, "open")
    assert datetime.fromisoformat(request["opened_at"]) == START + timedelta(minutes=1)
    assert datetime.fromisoformat(request["due_at"]) == START + timedelta(hours=4, minutes=1)
    assert (request["requester"], request["origin"], request["created_by"]) == ("Dana Wong", "rule", None)
    assert request["conversation"]["title"] == "Harbour group" and "gate" not in str(request)


async def test_staff_answers_in_the_same_thread_only(client: AsyncClient, world: World, source: dict) -> None:
    await sent(
        client,
        world,
        source,
        client_says("m1", 1, thread="7"),
        client_says("m2", 2, thread="7"),
    )
    await sent(client, world, source, staff_says("m3", 3), staff_says("m4", 4, thread="8"))
    assert await spans(client, world) == [(1, 2, "open")]
    await sent(client, world, source, staff_says("m5", 5, thread="7"))
    [request] = await listed(client, world)
    assert (request["status"], request["answered_number"]) == ("answered", 5)
    await sent(client, world, source, client_says("m6", 6, thread="7"))
    assert await spans(client, world) == [(1, 2, "answered"), (6, 6, "open")]


async def test_who_counts_as_a_client(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    bot = {"external_user_id": "900", "display_name": "Status bot", "is_bot": True}
    await sent(client, world, source, client_says("b1", 1) | {"sender": bot})
    assert await listed(client, world) == []
    await sent(client, world, source, says("502", "m2", 2))  # nobody's account
    await sent(client, world, source, client_says("b3", 3) | {"sender": bot})
    assert await spans(client, world) == [(2, 2, "open")]
    # An administrator who is not in the project is no staff of it.
    world.user("author").is_admin = True
    member = await db_session.scalar(
        select(Member).where(Member.user_id == world.user("author").id, Member.project_id == world.project.id)
    )
    await db_session.delete(member)
    await db_session.commit()
    await sent(client, world, source, staff_says("m4", 4))
    assert await spans(client, world) == [(2, 4, "open")]


async def test_old_history_opens_nothing(client: AsyncClient, world: World, source: dict) -> None:
    recent = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    await sent(
        client,
        world,
        source,
        client_says("m1", 1),
        client_says("m2", 2) | {"occurred_at": recent},
        mode="backfill",
    )
    assert await spans(client, world) == [(2, 2, "open")]


async def test_deleting_the_messages(client: AsyncClient, world: World, source: dict) -> None:
    await sent(client, world, source, client_says("m1", 1), client_says("m2", 2))
    await sent(client, world, source, client_says("m2", 2, text="Another word"))
    assert await spans(client, world) == [(1, 2, "open")]
    await sent(client, world, source, {"type": "delete", "external_id": "m1"})
    assert await spans(client, world) == [(2, 2, "open")]
    await sent(client, world, source, {"type": "delete", "external_id": "m2"})
    [request] = await listed(client, world)
    assert (request["status"], request["dismiss_reason"], request["dismissed_by"]) == (
        "dismissed",
        "message_removed",
        None,
    )
    assert (await act(client, world, "author", request, "reopen")).status_code == 409
    # It is no longer in the way of a new one.
    await sent(client, world, source, client_says("m3", 3))
    assert (3, 3, "open") in await spans(client, world)


@pytest.mark.parametrize("answers", [False, True])
async def test_a_staff_reaction_answers_when_the_project_says_so(
    client: AsyncClient, world: World, source: dict, answers: bool
) -> None:
    await configure(client, world, staff_reaction_answers=answers)
    await sent(client, world, source, client_says("m1", 1))
    reaction = {
        "type": "reaction",
        "external_id": "m1",
        "occurred_at": (START + timedelta(minutes=2)).isoformat(),
        "sender": {"external_user_id": "502"},
        "emoji": "+1",
        "action": "add",
    }
    await sent(client, world, source, reaction)
    assert await spans(client, world) == [(1, 1, "open")]
    await sent(client, world, source, reaction | {"sender": {"external_user_id": STAFF}})
    [request] = await listed(client, world)
    assert (request["status"], request["answered_number"]) == ("answered" if answers else "open", None)
    assert (request["answered_at"] is not None) is answers


# ---------------------------------------------------------------------------
# The project's settings
# ---------------------------------------------------------------------------


async def test_marked_only_waits_for_somebody_to_mark(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    shown = await configure(client, world, conversation_request_rule="marked_only", request_gap_hours=2)
    assert (shown["conversation_request_rule"], shown["request_gap_hours"]) == ("marked_only", 2)
    await sent(client, world, source, client_says("m1", 1), client_says("m2", 2))
    assert await listed(client, world) == []
    url = await in_chat(db_session, world, source, "passages/2/request/")
    assert (await call(client, world, "participant", "POST", url)).status_code == 404
    before = datetime.now(UTC)
    marked = await call(client, world, "author", "POST", url)
    assert marked.status_code == 200, marked.text
    request = marked.json()
    assert (request["first_number"], request["status"], request["origin"]) == (2, "open", "agent")  # by an API key
    assert request["created_by"]["id"] == world.user("author").id
    # It waits from now on, not from the day the message was sent.
    assert datetime.fromisoformat(request["due_at"]) >= before + timedelta(hours=2)
    assert (await call(client, world, "author", "POST", url)).json()["id"] == request["id"]
    await sent(client, world, source, client_says("m3", 3))
    assert await spans(client, world) == [(2, 3, "open")]


async def test_what_cannot_be_marked(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    bot = {"external_user_id": "900", "display_name": "Status bot", "is_bot": True}
    await sent(client, world, source, client_says("b1", 1) | {"sender": bot}, client_says("m2", 2), staff_says("m3", 3))

    async def mark(number: int) -> int:
        url = await in_chat(db_session, world, source, f"passages/{number}/request/")
        return (await call(client, world, "author", "POST", url)).status_code

    assert [await mark(n) for n in (1, 99, 2)] == [422, 404, 409]
    # A staff message can be one: somebody passed on what the client said by phone.
    assert await mark(3) == 200


async def test_overdue_with_and_without_a_needed_issue(client: AsyncClient, world: World, source: dict) -> None:
    await sent(client, world, source, client_says("m1", 1), staff_says("m2", 2), client_says("m3", 3))
    assert await spans(client, world) == [(1, 1, "answered"), (3, 3, "open")]
    assert await spans(client, world, "?overdue=true") == [(3, 3, "open")]
    await configure(client, world, request_requires_issue=True)
    assert await spans(client, world, "?overdue=true") == [(1, 1, "answered"), (3, 3, "open")]
    assert await spans(client, world, "?overdue=true&status=answered") == [(1, 1, "answered")]
    # Within its issue gap it is not.
    recent = datetime.now(UTC) - timedelta(hours=5)
    await sent(
        client,
        world,
        source,
        client_says("m4", 4, thread="9") | {"occurred_at": recent.isoformat()},
        staff_says("m5", 5, thread="9") | {"occurred_at": (recent + timedelta(minutes=1)).isoformat()},
    )
    assert (4, 4, "answered") in await spans(client, world)
    assert (4, 4, "answered") not in await spans(client, world, "?overdue=true")


async def test_the_settings_are_checked(client: AsyncClient, world: World) -> None:
    url = f"/api/v1/projects/{world.project.key}/"
    for bad in ({"request_gap_hours": 0}, {"request_issue_gap_hours": 2161}, {"conversation_request_rule": "never"}):
        assert (await call(client, world, "manager", "PATCH", url, json=bad)).status_code == 422
    assert (await call(client, world, "author", "PATCH", url, json={"request_gap_hours": 3})).status_code == 403
    assert (await call(client, world, "author", "GET", url)).json()["request_gap_hours"] == 4


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


async def test_assign_dismiss_and_reopen(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, "The gate is shut", "Please open it")
    me = world.user("author").id
    # The member may read conversations, but not this one.
    for nobody in (world.user("member").id, world.user("other_member").id, 2_000_000_000):
        refused = await act(client, world, "author", request, assignee_id=nobody)
        assert refused.status_code == 422, nobody
    assigned = await act(client, world, "author", request, assignee_id=me)
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assignee"]["id"] == me
    assert (await act(client, world, "author", request, "dismiss")).status_code == 409  # read before that
    mine = (await call(client, world, "author", "GET", MINE)).json()
    assert [r["id"] for r in mine["items"]] == [request["id"]] and mine["total_count"] == 1

    request = assigned.json()
    assert (await act(client, world, "author", request, "reopen")).status_code == 409  # it is open
    assert (await act(client, world, "author", request, "dismiss", reason="message_removed")).status_code == 422
    dismissed = await act(client, world, "author", request, "dismiss", reason="Wrong  chat")
    assert dismissed.status_code == 200, dismissed.text
    request = dismissed.json()
    assert (request["status"], request["dismiss_reason"], request["dismissed_by"]["id"]) == (
        "dismissed",
        "Wrong chat",
        me,
    )
    assert (await act(client, world, "author", request, "dismiss")).status_code == 409

    before = datetime.now(UTC)
    request = (await act(client, world, "author", request, "reopen")).json()
    assert (request["status"], request["dismiss_reason"], request["dismissed_by"]) == ("open", None, None)
    assert datetime.fromisoformat(request["due_at"]) >= before + timedelta(hours=4) and not request["overdue"]
    cleared = await act(client, world, "author", request, assignee_id=None)
    assert cleared.json()["assignee"] is None
    assert (await call(client, world, "author", "GET", MINE)).json()["total_count"] == 0

    rows = await _events(db_session)
    assert [r.event_type for r in rows] == ["conversation_request_dismissed", "conversation_request_reopened"]
    assert all(r.details["request_id"] == request["id"] and "Wrong" not in str(r.details) for r in rows)


async def test_filters(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    await connect(client, world, source, chat_id="-77")
    request = await one_request(client, world, source, "The gate is shut")
    number = request["conversation"]["number"]
    assert len(await listed(client, world, query=f"?conversation={number}")) == 1
    assert await listed(client, world, query=f"?conversation={number + 1}") == []
    assert await listed(client, world, query=f"?assignee={world.user('author').id}") == []
    assert await listed(client, world, query="?client=999999") == []
    assert len(await listed(client, world, query="?status=open")) == 1
    assert await listed(client, world, query="?status=linked") == []


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


async def test_a_link_from_the_second_message_and_its_removal(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    issue = await add_issue(db_session, world, "gate")
    other = await add_issue(db_session, world, "second")
    await one_request(client, world, source, "The gate is shut", "Please open it", "Thanks")
    made = await link_to(client, db_session, world, source, 2, issue.display_key)
    assert made.status_code == 201, made.text
    assert (made.json()["numbers"], made.json()["target_ref"]) == ([2], issue.display_key)
    [request] = await listed(client, world)
    assert (request["status"], request["issue"]["ref"]) == ("linked", issue.display_key)
    assert (await act(client, world, "author", request, "dismiss")).status_code == 409
    again = await link_to(client, db_session, world, source, 2, issue.display_key)
    assert (again.status_code, again.json()["errors"][0]["code"]) == (422, "link_exists")

    # A second link: the first issue counts while it is linked.
    second = await link_to(client, db_session, world, source, 1, other.display_key, last=3)
    assert second.json()["numbers"] == [1, 2, 3]
    assert (await listed(client, world))[0]["issue"]["ref"] == issue.display_key
    links = await in_chat(db_session, world, source, "links/")
    assert len((await call(client, world, "author", "GET", links)).json()) == 2
    assert (await call(client, world, "author", "DELETE", f"{links}{made.json()['id']}/")).status_code == 204
    assert (await listed(client, world))[0]["issue"]["ref"] == other.display_key
    assert (await call(client, world, "author", "DELETE", f"{links}{second.json()['id']}/")).status_code == 204
    [request] = await listed(client, world)
    assert (request["status"], request["issue"]) == ("open", None)
    assert (await call(client, world, "author", "DELETE", f"{links}{made.json()['id']}/")).status_code == 404

    # Answered meanwhile: removing the link does not make it wait again.
    made = await link_to(client, db_session, world, source, 2, issue.display_key)
    await sent(client, world, source, staff_says("s9", 9))
    assert (await listed(client, world))[0]["status"] == "linked"
    await call(client, world, "author", "DELETE", f"{links}{made.json()['id']}/")
    assert (await listed(client, world))[0]["status"] == "answered"


async def test_a_wiki_page_or_an_unrelated_message_links_no_request(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    issue = await add_issue(db_session, world, "gate")
    await sent(
        client,
        world,
        source,
        client_says("m1", 1),
        staff_says("m2", 2),
        client_says("m3", 3, thread="5"),
    )
    assert (await link_to(client, db_session, world, source, 2, issue.display_key)).status_code == 201
    assert {status for _f, _l, status in await spans(client, world)} == {"answered", "open"}


async def test_ranges_are_by_time_within_a_thread(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    issue = await add_issue(db_session, world, "gate")
    await sent(
        client,
        world,
        source,
        client_says("m1", 1),
        client_says("m2", 5),
        client_says("t3", 3, thread="5"),
    )
    await sent(client, world, source, client_says("m4", 4))
    ref = issue.display_key
    assert (await link_to(client, db_session, world, source, 1, ref, last=2)).json()["numbers"] == [1, 4, 2]
    codes = [
        (await link_to(client, db_session, world, source, first, ref, last=last)).status_code
        for first, last in ((2, 1), (1, 3), (1, 99), (99, None))
    ]
    assert codes == [422, 422, 404, 404]


async def test_who_may_link(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    private = await add_issue(db_session, world, "private", private_by="manager")
    await one_request(client, world, source, "The gate is shut")
    assert (await link_to(client, db_session, world, source, 1, private.display_key)).status_code == 404
    assert (await listed(client, world))[0]["status"] == "open"


async def _unlink(client: AsyncClient, db: AsyncSession, world: World, source: dict, link: dict) -> None:
    url = await in_chat(db, world, source, f"links/{link['id']}/")
    assert (await call(client, world, "author", "DELETE", url)).status_code == 204


@pytest.mark.parametrize("left", [True, False])
async def test_a_link_outlives_its_deleted_message(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, left: bool
) -> None:
    issue, other = await add_issue(db_session, world, "gate"), await add_issue(db_session, world, "second")
    await one_request(client, world, source, "First", "Second")
    link = (await link_to(client, db_session, world, source, 2, issue.display_key)).json()
    gone = ("q2",) if left else ("q1", "q2")
    await sent(client, world, source, *({"type": "delete", "external_id": name} for name in gone))
    assert (await listed(client, world))[0]["issue"]["ref"] == issue.display_key
    if left:  # the first issue still counts
        second = (await link_to(client, db_session, world, source, 1, other.display_key)).json()
        assert (await listed(client, world))[0]["issue"]["ref"] == issue.display_key
        await _unlink(client, db_session, world, source, second)
    await _unlink(client, db_session, world, source, link)
    [request] = await listed(client, world)
    if left:
        assert (request["status"], request["last_number"]) == ("open", 1)
    else:
        assert (request["status"], request["dismiss_reason"]) == ("dismissed", "message_removed")


async def test_links_made_before_a_message_is_marked_or_reopened_count(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    issue = await add_issue(db_session, world, "gate")
    request = await one_request(client, world, source, "First", "Second")
    assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    await link_to(client, db_session, world, source, 2, issue.display_key)
    assert (await listed(client, world))[0]["status"] == "dismissed"
    reopened = (await act(client, world, "author", request, "reopen")).json()
    assert (reopened["status"], reopened["issue"]["ref"]) == ("linked", issue.display_key)

    await configure(client, world, conversation_request_rule="marked_only")
    await sent(client, world, source, client_says("m3", 3))
    await link_to(client, db_session, world, source, 3, issue.display_key)
    url = await in_chat(db_session, world, source, "passages/3/request/")
    assert (await call(client, world, "author", "POST", url)).json()["status"] == "linked"


async def test_deleting_one_of_two_linked_issues_leaves_the_other(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    first, second = await add_issue(db_session, world, "gate"), await add_issue(db_session, world, "second")
    await one_request(client, world, source, "First")
    for issue in (first, second):
        await link_to(client, db_session, world, source, 1, issue.display_key)
    second_ref = second.display_key
    await IssueService().delete(db_session, first, world.user("author"))
    await db_session.commit()
    [request] = await listed(client, world)
    assert (request["status"], request["issue"]["ref"]) == ("linked", second_ref)
    await IssueService().delete(db_session, second, None)
    await db_session.commit()
    [request] = await listed(client, world)
    assert (request["status"], request["issue"]) == ("open", None)


async def test_an_issue_deleted_past_the_service_opens_its_request_again(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    issue = await add_issue(db_session, world, "gate")
    request = await one_request(client, world, source, "The gate is shut")
    await link_to(client, db_session, world, source, 1, issue.display_key)
    assert (await request_row(db_session, request["id"])).issue_id == issue.id
    await db_session.delete(issue)
    await db_session.commit()
    row = await request_row(db_session, request["id"])
    assert (row.status, row.issue_id) == ("open", None)
