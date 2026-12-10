"""``POST /api/v1/refs/resolve/``: the ref check over REST, authenticated by API keys as a real client is.

The service has its own tests (``tests/services/test_ref_resolution.py``);
these check the route: the body, the order of the answers, the limit, and
that an agent's key binds it to the person it works for.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import RESOLVE_REFS_MAX
from specivo.models.meeting import MeetingParticipant
from specivo.services.meeting_conversation import sync_access
from specivo.testing.factories.meeting import PassageFactory, add_meeting
from tests.integration.meeting_world import World, add_issue, build_world, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/refs/resolve/"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "RFA")
    await add_issue(db_session, w, "open")
    await add_issue(db_session, w, "private", private_by="author")
    restricted = await add_meeting(
        db_session, project_id=w.project.id, number=1, author_id=w.user("author").id, visibility="participants"
    )
    db_session.add(PassageFactory.build(conversation_id=restricted.conversation_id, project_id=w.project.id, number=1))
    # The agent is in the meeting; the person it works for (member) is not.
    db_session.add(MeetingParticipant(meeting_id=restricted.id, user_id=w.user("agent").id))
    await db_session.flush()
    await sync_access(db_session, restricted)
    await db_session.commit()
    return w


async def test_answers_in_order_with_since(client: AsyncClient, world: World) -> None:
    refs = ["RFA-1", "RFA-2", "RFA-999", "meeting:RFA/1#p1", "rfa-1", "chat:RFA/1"]
    resp = await call(client, world, "author", "POST", URL, json={"refs": refs, "since": "2020-01-01T00:00:00Z"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["since"].startswith("2020-01-01T00:00:00")
    items = body["items"]
    assert [i["ref"] for i in items] == refs
    assert [i["visible"] for i in items] == [True, True, False, True, True, False]
    assert items[0]["url"] == "/issue/RFA-1/" and items[0]["changed"] is True and items[0]["current"] is None
    # Only another item ref is a correction; the same ref in another case is not.
    assert items[4]["current"] is None and items[4]["url"] == "/issue/RFA-1/"
    assert items[5]["error"] == "unknown_type"
    assert {k: v for k, v in items[2].items() if k != "ref"} == {
        "visible": False,
        "current": None,
        "url": None,
        "updated_at": None,
        "changed": None,
        "error": None,
    }


async def test_a_hidden_ref_answers_like_a_missing_one(client: AsyncClient, world: World) -> None:
    resp = await call(client, world, "member", "POST", URL, json={"refs": ["RFA-2", "RFA-999"]})
    hidden, missing = resp.json()["items"]
    assert {**hidden, "ref": None} == {**missing, "ref": None}


async def test_an_agent_key_is_bound_by_its_person(client: AsyncClient, world: World) -> None:
    refs = ["meeting:RFA/1", "meeting:RFA/1#p1"]
    agent = await call(client, world, "agent", "POST", URL, json={"refs": refs})
    assert [i["visible"] for i in agent.json()["items"]] == [False, False]
    author = await call(client, world, "author", "POST", URL, json={"refs": refs})
    assert [i["visible"] for i in author.json()["items"]] == [True, True]


async def test_the_batch_limit_and_an_empty_batch_are_refused(client: AsyncClient, world: World) -> None:
    too_many = await call(client, world, "author", "POST", URL, json={"refs": ["RFA-1"] * (RESOLVE_REFS_MAX + 1)})
    assert too_many.status_code == 422
    empty = await call(client, world, "author", "POST", URL, json={"refs": []})
    assert empty.status_code == 422


async def test_needs_a_signed_in_caller_while_anonymous_access_is_off(client: AsyncClient, world: World) -> None:
    resp = await call(client, world, None, "POST", URL, json={"refs": ["RFA-1"]})
    assert resp.status_code == 401
