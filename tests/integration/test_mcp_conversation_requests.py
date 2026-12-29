"""Requests of chats and the reports over MCP, and what an agent may do for the person it works for.

``author`` owns the ``members`` chat; ``agent_for_author`` is in it. ``agent``
is in it too and works for ``member``, who is not. ``bot_free`` works for
nobody and is in it.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.request import Request
from specivo.mcp.register.conversations import (
    specivo_conversation_report,
    specivo_conversation_requests,
    specivo_read_conversation,
)
from specivo.models.issue import Issue
from specivo.models.lookups import Tracker
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.factories.user import ServiceAccountFactory
from tests.integration.ingest_world import conversation_of, sent
from tests.integration.mcp_meeting_world import (
    audit_rows,
    call,
    refused_fresh,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, add_issue, forget_audit_throttle, join
from tests.integration.request_world import build_request_world, client_says, staff_says, with_staff

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

REF, KEY = "chat:MCQ/1", "MCQ"
WORDS = "The gate code is 7731"
WRITES: tuple[dict[str, Any], ...] = (
    {"op": "link", "other_ref": "MCQ-1"},
    {"op": "create_issue", "subject": "Gate"},
    {"op": "assign", "assignee": "me"},
    {"op": "dismiss"},
    {"op": "reopen"},
)


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, KEY)
    free = ServiceAccountFactory.build(login="mcq_free", display_name="MCQ free", status="active", works_for_id=None)
    db_session.add(free)
    await db_session.flush()
    editor = await db_session.scalar(select(Role).where(Role.name == "MCQ Editor"))
    assert editor is not None
    await join(db_session, free, world.project, editor)
    _key, raw = await ApiKeyService().create_key(db_session, free.id, "mcq_free")
    world.users["bot_free"], world.keys["bot_free"] = free, raw
    await db_session.commit()
    clear_role_cache(db_session)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """The chat with one open request of two messages."""
    source = await with_staff(client, db_session, world)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    db_session.add_all(
        ConversationMember(conversation_id=chat.id, user_id=world.user(n).id, role="member", origin="person")
        for n in ("agent_for_author", "agent", "bot_free")
    )
    await db_session.commit()
    await sent(client, world, source, client_says("m1", 1, text=WORDS), client_says("m2", 2, text="Hello?"))
    return source


async def _run(world: World, who: str, op: str, **arguments: Any) -> str:
    return await call(world, who, specivo_conversation_requests, op=op, **arguments)


async def _request_id(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.max(Request.id))) or 0)


async def _tracker(db: AsyncSession, world: World) -> str:
    return str(await db.scalar(select(Tracker.name).where(Tracker.id == world.tracker_id)))


async def test_list(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    request_id = await _request_id(db_session)
    for arguments in ({"project_key": KEY}, {"ref": REF}, {"project_key": KEY, "status": "open"}):
        text = await _run(world, "author", "list", **arguments)
        assert f'#{request_id} {REF} p1-p2 [open, overdue] from "Dana Wong"; waiting since 2026-12-03 03:01' in text
        assert "1 of 1" in text and "assigned to nobody" in text and "7731" not in text
    for arguments in ({"status": "linked"}, {"assignee": "me"}):
        assert "0 of 0" in await _run(world, "author", "list", project_key=KEY, **arguments)
    assert "0 of 0" in await _run(world, "author", "list")
    await _run(world, "author", "assign", project_key=KEY, request_id=request_id, assignee="me")
    assert "1 of 1" in await _run(world, "author", "list")
    assert "1 of 1" in await _run(world, "author", "list", project_key=KEY, assignee=world.user("author").login)
    for who in ("member", "agent"):
        text = await _run(world, who, "list", project_key=KEY)
        assert "0 of 0" in text and "Dana" not in text, who
    for who in ("outsider", "other_member"):
        assert "Project 'MCQ' not found" in await refused_fresh(
            db_session, world, who, specivo_conversation_requests, op="list", project_key=KEY
        )


async def test_the_life_of_a_request(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    issue = await add_issue(db_session, world, "gate")
    one = {"project_key": KEY, "request_id": await _request_id(db_session)}
    assigned = await _run(world, "agent_for_author", "assign", **one, assignee=world.user("author").login)
    assert "Assigned." in assigned and f"({world.user('author').login})" in assigned
    assert "assigned to nobody" in await _run(world, "author", "assign", **one, assignee="none")
    assert "[dismissed] " in await _run(world, "author", "dismiss", **one, reason="Said on the phone")
    assert 'reason "Said on the phone"' in await _run(world, "author", "list", project_key=KEY)
    assert "[open] " in await _run(world, "author", "reopen", **one)
    stale = await refused_fresh(
        db_session, world, "author", specivo_conversation_requests, op="dismiss", **one, lock_version=0
    )
    assert "changed" in stale or "modified" in stale
    for op, more in (("link", {"other_ref": issue.display_key}), ("reopen", {})):
        late = await refused_fresh(
            db_session, world, "author", specivo_conversation_requests, op=op, **one, **more, lock_version=0
        )
        assert "changed" in late, op
    linked = await _run(world, "author", "link", **one, other_ref=issue.display_key)
    assert "[linked] " in linked and f'issue {issue.display_key} "gate subject"' in linked
    again = await _run(world, "author", "link", **one, other_ref=issue.display_key)
    assert "nothing was changed" in again and "[linked]" in again
    rows = await audit_rows(db_session, world.user("agent_for_author").id, "resource_access")
    assert rows[-1].details["on_behalf_of"] == world.user("author").id
    assert (rows[-1].details["tool"], rows[-1].details["op"]) == ("conversation_requests", "assign")


async def test_mark(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    await sent(client, world, source, staff_says("m3", 3), staff_says("m4", 4))
    marked = await _run(world, "author", "mark", ref=REF, number=4)
    assert f"p4 of {REF} is a request." in marked and "p4 [open]" in marked
    assert "p4 [open]" in await _run(world, "author", "mark", ref=REF, number=4)
    assert await db_session.scalar(select(func.count()).select_from(Request)) == 2


async def test_an_issue_without_the_clients_words(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    one = {
        "project_key": KEY,
        "request_id": await _request_id(db_session),
        "tracker": await _tracker(db_session, world),
    }
    made = await _run(world, "author", "create_issue", **one, subject="Gate is shut", assignee="me")
    assert "words were not copied" in made and "[linked]" in made
    issue = await db_session.scalar(select(Issue).where(Issue.subject == "Gate is shut"))
    assert issue is not None and "7731" not in (issue.description or "")
    assert issue.display_key in made and issue.assigned_to_id == world.user("author").id


async def test_an_issue_with_them_when_asked(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    one = {"project_key": KEY, "request_id": await _request_id(db_session), "tracker": str(world.tracker_id)}
    made = await _run(world, "agent_for_author", "create_issue", **one, subject="Gate", copy_quote=True, numbers=[1])
    issue = await db_session.scalar(select(Issue).where(Issue.subject == "Gate"))
    assert "were copied into" in made and issue is not None and "7731" in (issue.description or "")
    assert "Hello" not in (issue.description or "")  # the message nobody named


async def test_the_words_are_copied_by_default_from_an_open_chat(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    chat = await conversation_of(db_session, source)
    assert chat is not None
    chat.access = "project"
    await db_session.commit()
    one = {"project_key": KEY, "request_id": await _request_id(db_session), "tracker": str(world.tracker_id)}
    unnamed = await refused_fresh(
        db_session, world, "author", specivo_conversation_requests, op="create_issue", **one, subject="Gate"
    )
    assert "several messages (1, 2)" in unnamed
    made = await _run(world, "author", "create_issue", **one, subject="Gate", numbers=[1, 2])
    issue = await db_session.scalar(select(Issue).where(Issue.subject == "Gate"))
    assert "were copied into" in made and issue is not None and "7731" in (issue.description or "")


async def test_no_issue_from_words_that_changed_since_they_were_read(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    one = {"project_key": KEY, "request_id": await _request_id(db_session), "tracker": str(world.tracker_id)}
    one |= {"subject": "Gate", "copy_quote": True, "numbers": [1]}
    passage = await db_session.scalar(select(Passage).where(Passage.number == 1, Passage.kind == "chat"))
    assert passage is not None and passage.lock_version == 1
    passage.text = "Something else"
    await db_session.commit()
    tool = specivo_conversation_requests
    late = await refused_fresh(db_session, world, "author", tool, op="create_issue", **one, versions=[1])
    assert "changed since you read it" in late
    assert "; v2] Something else" in await call(world, "author", specivo_read_conversation, ref=REF)
    made = await _run(world, "author", "create_issue", **one, versions=[2])
    assert "were copied into" in made


async def test_nobody_outside_the_chat_changes_a_request(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request_id = await _request_id(db_session)
    agent_id, person_id = world.user("agent").id, world.user("member").id
    for write in WRITES:
        extra = {"tracker": str(world.tracker_id)} if write["op"] == "create_issue" else {}
        for who in ("member", "agent", "outsider", "other_member"):
            answers = [
                await refused_fresh(
                    db_session,
                    world,
                    who,
                    specivo_conversation_requests,
                    project_key=KEY,
                    request_id=wanted,
                    **write,
                    **extra,
                )
                for wanted in (request_id, request_id + 1000)
            ]
            assert answers[0] == answers[1] and "not found" in answers[0], (who, write)
    assert "not found" in await refused_fresh(
        db_session, world, "agent", specivo_conversation_requests, op="mark", ref=REF, number=1
    )
    rows = await audit_rows(db_session, agent_id, "on_behalf_of_refused")
    assert rows and {row.details["on_behalf_of"] for row in rows} == {person_id}
    assert "Harbour" not in str([row.details for row in rows])
    request = await db_session.get_one(Request, request_id, populate_existing=True)
    assert (request.status, request.assignee_id) == ("open", None)


async def test_an_autonomous_agent_works_by_its_own_rights(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    one = {"project_key": KEY, "request_id": await _request_id(db_session)}
    assert "[dismissed]" in await _run(world, "bot_free", "dismiss", **one)
    [row] = await audit_rows(db_session, world.user("bot_free").id, "resource_access")
    assert row.details["autonomous"] is True


async def test_suggestions(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    request_id = await _request_id(db_session)
    whole = {"kind": "no_reply_needed", "passage_numbers": [1, 2], "quote": "Hello?"}
    wrong = {"kind": "request", "passage_numbers": [1], "quote": "Open the gate, please"}
    answer = await _run(world, "agent_for_author", "suggest", ref=REF, items=[whole, wrong])
    assert "Suggested 1 of 2" in answer and "item 1: dropped, already_a_request" in answer
    suggestion_id = int(answer.split("suggested #")[1].split()[0])
    listed = await _run(world, "author", "suggestions", ref=REF)
    assert f"#{suggestion_id} p1, p2 needs no reply (request #{request_id}) [proposed]; by agent" in listed
    assert "7731" not in listed
    one = {"ref": REF, "suggestion_id": suggestion_id}
    refused = await refused_fresh(
        db_session, world, "author", specivo_conversation_requests, op="accept_suggestion", **one
    )
    assert "does not let agents" in refused
    for who in ("member", "agent", "outsider"):
        for arguments in ({"op": "suggestions"}, {"op": "accept_suggestion", "suggestion_id": suggestion_id}):
            hidden = await refused_fresh(db_session, world, who, specivo_conversation_requests, ref=REF, **arguments)
            assert "not found" in hidden, (who, arguments)
    world.project.settings = {**(world.project.settings or {}), "ai_agent_confirm": True}
    await db_session.commit()
    own = await refused_fresh(
        db_session, world, "agent_for_author", specivo_conversation_requests, op="accept_suggestion", **one
    )
    assert "by the agent that made it" in own
    assert f"dismissed request #{request_id} [dismissed]" in await _run(world, "author", "accept_suggestion", **one)
    assert "0." in await _run(world, "author", "suggestions", ref=REF)


async def test_a_rejected_suggestion(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    world.project.settings = {**(world.project.settings or {}), "ai_agent_confirm": True}
    await db_session.commit()
    whole = {"kind": "no_reply_needed", "passage_numbers": [1, 2], "quote": "Hello?"}
    answer = await _run(world, "agent_for_author", "suggest", ref=REF, items=[whole])
    suggestion_id = int(answer.split("suggested #")[1].split()[0])
    assert "Rejected" in await _run(world, "author", "reject_suggestion", ref=REF, suggestion_id=suggestion_id)
    again = await _run(world, "agent_for_author", "suggest", ref=REF, items=[whole])
    assert "dropped, already_suggested" in again
    assert "[open" in await _run(world, "author", "list", project_key=KEY)


async def test_missing_arguments(world: World, db_session: AsyncSession, source: dict) -> None:
    one = {"project_key": KEY, "request_id": 1}
    for arguments, words in (
        ({"op": "dismiss", "project_key": KEY}, "op='dismiss' needs request_id"),
        ({"op": "dismiss", "request_id": 1}, "op='dismiss' needs project_key"),
        ({"op": "mark", "ref": REF}, "op='mark' needs number"),
        ({"op": "link", **one}, "op='link' needs other_ref"),
        ({"op": "assign", **one}, "op='assign' needs assignee"),
        ({"op": "create_issue", **one, "tracker": "1"}, "op='create_issue' needs subject"),
        ({"op": "create_issue", **one, "subject": "x"}, "needs tracker"),
        ({"op": "list", "assignee": "me"}, "need project_key"),
        ({"op": "erase"}, "Invalid op"),
        ({"op": "suggestions"}, "op='suggestions' needs ref"),
        ({"op": "suggest", "ref": REF}, "op='suggest' needs items"),
        ({"op": "accept_suggestion", "ref": REF}, "needs suggestion_id"),
    ):
        answer = await refused_fresh(db_session, world, "author", specivo_conversation_requests, **arguments)
        assert words in answer, arguments


async def test_the_reports(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    async def report(who: str, **arguments: Any) -> str:
        return await call(world, who, specivo_conversation_report, project_key=KEY, **arguments)

    for who in ("author", "agent_for_author", "bot_free"):
        assert "Total: open 1, overdue 1" in await report(who, report="requests", days=366), who
        assert "- no client: open 1" in await report(who, report="requests"), who
    for who in ("member", "agent"):
        assert "Total: open 0, overdue 0" in await report(who, report="requests"), who
    chat = await conversation_of(db_session, source)
    assert chat is not None
    made = await client.post(
        "/api/v1/clients/",
        json={"name": "Harbour Lines", "projects": [{"key": KEY, "dedicated": True}]},
        headers={"Authorization": f"Bearer {world.keys['admin']}"},
    )
    assert made.status_code == 201, made.text
    await add_issue(db_session, world, "gate")
    silent = await report("author", report="client_activity")
    assert "- Harbour Lines (" in silent and "[SILENT, no chat you can open]: 1 new issues" in silent
    chat.client_id = made.json()["id"]
    await db_session.commit()
    spoken = await report("author", report="client_activity")
    assert "- Harbour Lines (" in spoken and "no chat you can open" not in spoken
    # To somebody outside, as if the client had no chat.
    assert await report("agent", report="client_activity") == silent
    for who in ("outsider", "other_member", "issues_only"):
        answer = await refused_fresh(
            db_session, world, who, specivo_conversation_report, project_key=KEY, report="requests"
        )
        assert "Project 'MCQ' not found" in answer, who
    assert "between 1 and 180" in await refused_fresh(
        db_session, world, "author", specivo_conversation_report, project_key=KEY, report="client_activity", days=181
    )
