"""Suggestions about requests: what an agent may propose, and what a person's decision does."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import token_headers
from tests.integration.chat_people_world import CLIENT
from tests.integration.conversation_search_world import redact
from tests.integration.erasure_world import account, erase
from tests.integration.ingest_world import START, conversation_of, sent, stored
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
    says,
    spans,
    staff_says,
    with_staff,
)
from tests.integration.suggestion_world import (
    AGENT,
    decide,
    decide_signed_in,
    item,
    join_chat,
    outcomes,
    propose,
    rows_of,
    signed_in,
    suggestions_url,
    waiting,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

WORDS = "Could you open the gate at nine?"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_request_world(db_session, "RSG")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """A chat the agent is in; nothing is a request until somebody says so."""
    await configure(client, world, conversation_request_rule="marked_only")
    source = await with_staff(client, db_session, world)
    await join_chat(db_session, world, source, AGENT)
    return source


async def _said(client: AsyncClient, world: World, source: dict) -> None:
    """1 to 3 by the client, 4 by staff, 5 by the client in a thread."""
    await sent(
        client,
        world,
        source,
        client_says("c1", 1, text="Good morning"),
        client_says("c2", 2, text=WORDS),
        client_says("c3", 3, text="The one\nby the harbour"),
        staff_says("s1", 4, text="Looking into it"),
        client_says("c4", 5, text="Thanks a lot", thread="9"),
    )


async def _suggested(client: AsyncClient, db: AsyncSession, world: World, source: dict) -> dict:
    await _said(client, world, source)
    assert await outcomes(client, db, world, source, item("request", [2, 3], "open the gate")) == ["proposed"]
    [suggestion] = await waiting(client, db, world, source)
    return suggestion


async def test_each_item_is_checked_against_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _said(client, world, source)
    assert await outcomes(
        client,
        db_session,
        world,
        source,
        item("request", [2, 99], "open the gate"),
        item("request", [4], "Looking into it"),
        item("request", [3, 5], "Thanks a lot"),
        item("request", [2], "please let us in at nine"),  # a paraphrase
        item("request", [2], "Good morning"),  # said, but in another message
        {**item("request", [2], "open the gate"), "note": "x"},
        item("request", [], "open the gate"),
        item("urgent", [2], "open the gate"),
        "open the gate",
        item("no_reply_needed", [5], "Thanks a lot"),
        item("request", [3], "one by  the harbour"),  # white space aside, it is what was said
        item("request", [2, 3], "open the gate"),  # 3 was suggested just now
    ) == [
        "message_not_found",
        "not_a_client_message",
        "several_threads",
        "quote_not_in_messages",
        "quote_not_in_messages",
        "invalid",
        "invalid",
        "invalid",
        "invalid",
        "no_open_request",
        "proposed",
        "already_suggested",
    ]
    [suggestion] = await waiting(client, db_session, world, source)
    assert (suggestion["kind"], suggestion["passage_numbers"], suggestion["status"]) == ("request", [3], "proposed")
    assert (suggestion["origin"], suggestion["proposed_by"]["id"]) == ("agent", world.user(AGENT).id)
    assert suggestion["on_behalf_of"]["id"] == world.user("author").id
    assert await listed(client, world) == []


async def test_the_messages_of_a_request_follow_each_other(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Accepting would take in what is between: another client's question, or a staff answer."""
    await _said(client, world, source)
    await sent(client, world, source, client_says("c7", 7, text="Is it open?"), client_says("c8", 8, text="Hello?"))
    assert await outcomes(
        client,
        db_session,
        world,
        source,
        item("request", [1, 3], "Good morning"),
        item("request", [3, 6], "Is it open?"),
        item("request", [6, 7], "Is it open?"),
        item("request", [1, 2, 3], "Good morning"),
    ) == ["messages_in_between", "messages_in_between", "proposed", "proposed"]
    # A message that arrives late, between two that were suggested, is one the proposer has not read.
    between = (START + timedelta(minutes=7, seconds=30)).isoformat()
    late = says("888", "late", 7, text="Wrong gate", occurred_at=between)
    await sent(client, world, source, late)
    [left] = await waiting(client, db_session, world, source)
    assert left["passage_numbers"] == [1, 2, 3]


async def test_a_grown_request_can_be_suggested_again(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await configure(client, world, conversation_request_rule="every_client_message")
    await sent(client, world, source, client_says("c1", 1, text="Great"))
    assert await outcomes(client, db_session, world, source, item("no_reply_needed", [1], "Great")) == ["proposed"]
    await sent(client, world, source, client_says("c2", 2, text="Thank you!"))
    assert await waiting(client, db_session, world, source) == []
    chat = await conversation_of(db_session, source)
    assert chat is not None
    assert (await conversations.suggestion_material(db_session, chat, 100)).about == [[1, 2]]
    assert await outcomes(client, db_session, world, source, item("no_reply_needed", [1, 2], "Great")) == ["proposed"]
    assert (await conversations.suggestion_material(db_session, chat, 100)).about == []


async def test_the_channel_of_a_decision_is_kept(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _said(client, world, source)
    quotes = [item("request", [n], words) for n, words in ((1, "Good"), (3, "harbour"), (5, "Thanks"))]
    assert await outcomes(client, db_session, world, source, *quotes) == ["proposed"] * 3
    first, second, third = [row["id"] for row in await waiting(client, db_session, world, source)]
    project = f"/api/v1/projects/{world.project.key}/"
    await signed_in(client, world, "manager", "PATCH", project, json={"ai_agent_confirm": True})
    token = await token_headers(client, world.user("author").login)
    by_token = await client.post(await suggestions_url(db_session, world, source, f"{first}/accept/"), headers=token)
    by_key = await decide(client, db_session, world, source, second, "accept", "author")
    by_person = await decide_signed_in(client, db_session, world, source, third, "accept")
    channels = [resp.json()["suggestion"]["decided_channel"] for resp in (by_token, by_key, by_person)]
    assert channels == ["login_token", "api_key", "browser"]


async def test_only_an_agent_proposes(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _said(client, world, source)
    url = await suggestions_url(db_session, world, source)
    resp = await signed_in(client, world, "author", "POST", url, json={"items": [item("request", [2], WORDS)]})
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "suggestion_needs_agent")
    assert (await call(client, world, AGENT, "POST", url, json={"items": []})).status_code == 422
    assert await rows_of(db_session) == []


async def test_an_accepted_request_waits_like_a_marked_one(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    suggestion = await _suggested(client, db_session, world, source)
    resp = await decide_signed_in(client, db_session, world, source, suggestion["id"], "accept")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    author = world.user("author").id
    assert body["suggestion"]["status"] == "accepted"
    assert body["suggestion"]["decided_by"]["id"] == author
    request = body["request"]
    assert (request["first_number"], request["last_number"], request["status"]) == (2, 3, "open")
    assert (request["origin"], request["created_by"]["id"]) == ("agent", world.user(AGENT).id)
    assert request["confirmed_by"]["id"] == author
    [seen] = await listed(client, world)
    assert (seen["id"], seen["confirmed_by"]["id"]) == (request["id"], author)
    # The rule of bursts goes on from here: the client's next message is part of it, and an answer answers it.
    # It waits since it was accepted, so an answer is what staff write after that.
    soon = datetime.now(UTC) + timedelta(minutes=1)
    await sent(client, world, source, client_says("c9", 6, text="Hello?"))
    assert (await spans(client, world))[0][1:] == (6, "open")
    await sent(client, world, source, staff_says("s9", 7, occurred_at=soon.isoformat()))
    assert (await listed(client, world))[0]["status"] == "answered"
    again = await decide_signed_in(client, db_session, world, source, suggestion["id"], "accept")
    assert (again.status_code, again.json()["errors"][0]["code"]) == (409, "already_decided")
    assert await waiting(client, db_session, world, source) == []
    assert len(await waiting(client, db_session, world, source, query="?status=accepted")) == 1
    event = await db_session.scalar(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_request_suggestion_decided")
    )
    assert event is not None
    assert event.details is not None
    assert (event.user_id, event.details["decision"], event.details["request_id"]) == (
        author,
        "accepted",
        request["id"],
    )
    assert "gate" not in str(event.details)


async def test_accepting_follows_a_link_that_is_there_already(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    suggestion = await _suggested(client, db_session, world, source)
    issue = await add_issue(db_session, world, "gate")
    assert (await link_to(client, db_session, world, source, 2, issue.display_key)).status_code == 201
    body = (await decide_signed_in(client, db_session, world, source, suggestion["id"], "accept")).json()
    assert (body["request"]["status"], body["request"]["issue"]["ref"]) == ("linked", issue.display_key)


async def test_no_reply_needed_dismisses_the_whole_request(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await configure(client, world, conversation_request_rule="every_client_message")
    await sent(client, world, source, client_says("c1", 1, text="Great"), client_says("c2", 2, text="Thank you!"))
    assert await outcomes(
        client,
        db_session,
        world,
        source,
        item("no_reply_needed", [2], "Thank you!"),
        item("request", [2], "Thank you!"),
        item("no_reply_needed", [1, 2], "Thank you!"),
    ) == ["request_has_more_messages", "already_a_request", "proposed"]
    [suggestion], [request] = await waiting(client, db_session, world, source), await listed(client, world)
    assert suggestion["request_id"] == request["id"]
    assert request["status"] == "open"
    resp = await decide_signed_in(client, db_session, world, source, suggestion["id"], "accept")
    assert (resp.status_code, resp.json()["request"]["status"]) == (200, "dismissed")
    row = await request_row(db_session, request["id"])
    assert row.dismissed_by_id == world.user("author").id
    assert row.origin == "rule"


async def test_a_rejected_one_is_not_proposed_again(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    suggestion = await _suggested(client, db_session, world, source)
    resp = await decide_signed_in(client, db_session, world, source, suggestion["id"], "reject")
    assert (resp.status_code, resp.json()["status"]) == (200, "rejected")
    assert await listed(client, world) == []
    assert await outcomes(
        client, db_session, world, source, item("request", [2], "gate"), item("request", [1], "Good morning")
    ) == ["already_suggested", "proposed"]
    [kept] = await waiting(client, db_session, world, source, query="?status=rejected")
    assert kept["id"] == suggestion["id"]
    late = await decide_signed_in(client, db_session, world, source, suggestion["id"], "accept")
    assert late.status_code == 409


async def test_one_the_chat_moved_past_cannot_be_accepted(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Somebody marks a message, or an open request grows, between the proposal and the decision."""
    suggestion = await _suggested(client, db_session, world, source)
    url = (await suggestions_url(db_session, world, source)).replace("request-suggestions/", "passages/2/request/")
    assert (await call(client, world, "author", "POST", url)).status_code == 200
    assert await waiting(client, db_session, world, source) == []
    resp = await decide_signed_in(client, db_session, world, source, suggestion["id"], "accept")
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (409, "suggestion_stale")
    [request] = await listed(client, world)
    named = sorted({2, 3} if request["last_number"] == 3 else {2})
    assert await outcomes(client, db_session, world, source, item("no_reply_needed", named, "gate")) == ["proposed"]
    assert [row.kind for row in await rows_of(db_session)] == ["no_reply_needed"]  # the stale one went
    [suggestion] = await waiting(client, db_session, world, source)
    await sent(client, world, source, client_says("c8", 6, text="And the lights?"))
    resp = await decide_signed_in(client, db_session, world, source, suggestion["id"], "accept")
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (409, "suggestion_stale")
    assert (await listed(client, world))[0]["status"] == "open"


@pytest.mark.parametrize("event", ["edit", "delete", "redact"])
async def test_an_open_one_goes_with_the_words_it_was_made_from(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, event: str
) -> None:
    await _suggested(client, db_session, world, source)
    if event == "edit":
        await sent(client, world, source, client_says("c2", 2, text="Never mind", version=1))
    elif event == "delete":
        await sent(client, world, source, {"type": "delete", "external_id": "c2"})
    else:
        passage = next(p for p in await stored(db_session, source) if p.number == 2)
        await redact(client, world, await in_chat(db_session, world, source, "passages/2/redact/"), passage, "gate")
    assert await rows_of(db_session) == []


async def test_erasing_a_person_takes_the_open_ones_about_their_words(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _suggested(client, db_session, world, source)
    await sent(client, world, source, says("888", "other", 9, text="Which gate?", thread="7"))
    number = max(p.number for p in await stored(db_session, source))
    assert await outcomes(client, db_session, world, source, item("request", [number], "Which gate")) == ["proposed"]
    await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    assert [row.passage_numbers for row in await rows_of(db_session)] == [[number]]


async def test_which_agents_may_decide(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    suggestion = await _suggested(client, db_session, world, source)
    for who in (AGENT, "author"):
        for action in ("accept", "reject"):
            resp = await decide(client, db_session, world, source, suggestion["id"], action, who)
            assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "agent_accept_not_allowed"), (
                who,
                action,
            )
    project = f"/api/v1/projects/{world.project.key}/"
    on = await signed_in(client, world, "manager", "PATCH", project, json={"ai_agent_confirm": True})
    assert on.status_code == 200, on.text
    own = await decide(client, db_session, world, source, suggestion["id"], "accept", AGENT)
    assert (own.status_code, own.json()["errors"][0]["code"]) == (403, "agent_accept_not_allowed")
    assert [row.status for row in await rows_of(db_session)] == ["proposed"]
    other = await decide(client, db_session, world, source, suggestion["id"], "accept", "author")
    assert other.status_code == 200, other.text
    [row] = await rows_of(db_session)
    assert (row.decided_by_id, row.decided_via_api_key_id is not None) == (world.user("author").id, True)


async def test_who_may_not_manage_the_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """A reader sees them and changes nothing; who may not open the chat finds nothing."""
    suggestion = await _suggested(client, db_session, world, source)
    await join_chat(db_session, world, source, "participant", "agent")
    assert len(await waiting(client, db_session, world, source, "participant")) == 1
    one = f"{suggestion['id']}/"
    for who, code in (("participant", 403), ("member", 404), ("manager", 404), ("agent", 404), ("other_member", 404)):
        for tail in ("", "run/", f"{one}accept/", f"{one}reject/"):
            url = await suggestions_url(db_session, world, source, tail)
            resp = await call(client, world, who, "POST", url, json={"items": ["x"]} if not tail else None)
            assert resp.status_code == code, (who, tail, resp.text)
        if code == 404:
            url = await suggestions_url(db_session, world, source)
            assert (await call(client, world, who, "GET", url)).status_code == 404, who
    assert [row.status for row in await rows_of(db_session)] == ["proposed"]


async def test_an_autonomous_agent_proposes_by_its_own_rights(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _said(client, world, source)
    await join_chat(db_session, world, source, "agent")
    refused = await propose(client, db_session, world, source, item("request", [2], "gate"), who="agent")
    assert refused.status_code == 404
    world.user("agent").works_for_id = None
    await db_session.commit()
    resp = await propose(client, db_session, world, source, item("request", [2], "gate"), who="agent")
    assert resp.status_code == 200, resp.text
    [row] = await rows_of(db_session)
    assert (row.proposed_autonomous, row.proposed_on_behalf_of_id) == (True, None)
    assert row.proposed_by_id == world.user("agent").id


async def test_a_person_the_reader_may_not_list_is_not_named(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await _suggested(client, db_session, world, source)
    role = await db_session.scalar(select(Role).where(Role.name == "RSG Viewer"))
    assert role is not None
    role.users_visibility = USERS_VISIBILITY_MEMBERS
    [row] = await rows_of(db_session)
    row.proposed_on_behalf_of_id = world.user("outsider").id
    await db_session.commit()
    await join_chat(db_session, world, source, "participant")
    [seen] = await waiting(client, db_session, world, source, "participant")
    assert seen["on_behalf_of"] is None or seen["on_behalf_of"]["id"] is None
    assert world.user("outsider").display_name not in str(seen)


async def test_without_ai_every_route_answers(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, no_ai_instance: AiGuard
) -> None:
    """No model and no provider: requests work as before, and there is nothing to suggest from."""
    await _said(client, world, source)
    url = await suggestions_url(db_session, world, source)
    body = (await call(client, world, "author", "GET", url)).json()
    assert body == {"available": False, "items": []}
    run = await signed_in(client, world, "author", "POST", f"{url}run/")
    assert (run.status_code, run.json()["errors"][0]["code"]) == (409, "no_ai_provider")
    marked = await call(client, world, "author", "POST", url.replace("request-suggestions/", "passages/2/request/"))
    issues = f"/api/v1/projects/{world.project.key}/conversation-requests/{marked.json()['id']}/suggested-issues/"
    resp = await call(client, world, "author", "GET", issues)
    assert (resp.status_code, resp.json()) == (
        200,
        {"available": False, "indexed": False, "imported": False, "items": []},
    )
    assert (await act(client, world, "author", marked.json(), "dismiss")).status_code == 200
    no_ai_instance.assert_none()
