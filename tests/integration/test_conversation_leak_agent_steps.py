"""What an agent did in a restricted chat, as the pages about agents' work show it to people outside the chat.

An agent that is in the chat reads it and its requests, then comments on an issue everybody in the project reads. Who
manages the project may open the agent's session and the evidence trail of the comment, and must not learn from them
that there is a chat. Once the chat is open to the project they see the steps, and an administrator always does: the
positive controls. The steps in a chat or a meeting that was deleted are for administrators alone. A step that names
none, such as a request for the list of chats, tells only that a tool was used and is shown to all. A write over REST is
known by its route: with the number of a chat it is shown to who may open the chat. One that names no chat by number, a
request by its id or the start of a new chat, is for administrators alone.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import UpdateBase

from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.journal import Journal
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from tests.integration.agent_session_world import rebuild_read_model
from tests.integration.chat_leak_world import READERS, REDACTED, ChatLeakWorld, build_chat_leak_world
from tests.integration.leak_harness import Surface, as_read, request
from tests.integration.leak_mcp_harness import answer, tool
from tests.integration.leak_routes import served_paths
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

AGENT = "autonomous"
_SESSION = "/projects/{key}/agent-sessions/{session}/"
SURFACES = (
    Surface("events", "api", "/api/v1" + _SESSION + "events/"),
    Surface("timeline", "web", _SESSION + "timeline/"),
    Surface("page", "web", _SESSION),
    Surface("trail", "api", "/api/v1/evidence-trail/", params={"ref": "{write}"}),
    Surface("web.trail", "web", "/partials/evidence-trail/", params={"ref": "{write}"}),
)
#: A meeting that is no longer there; no number of a meeting is this high.
GONE_MEETING = "meeting:{key}/999"
#: Writes over REST: their rows hold no ref but the route and its parameters. Pages cut a value at 80 characters, so an
#: answer is searched for the start of the route.
MARKED = "/api/v1/projects/{project_key}/conversations/chat/{number}"
DISMISSED = "/api/v1/projects/{project_key}/conversation-requests/{request_id}"
STARTED = "/api/v1/projects/{project_key}/conversations/connect-codes/"
#: Steps that name no chat, and are in every answer.
NEUTRAL = ("show_issue", "list_conversations", "conversation_report")
every_surface = pytest.mark.parametrize("surface", SURFACES, ids=lambda s: s.id)


@pytest.fixture
async def chats(
    client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard, steady_readings: None
) -> ChatLeakWorld:
    """The world with a session of the agent: calls about the chat and others, then a comment."""
    cw = await build_chat_leak_world(client, db_session)
    agent, issue, now = cw.users[AGENT], cw.world.issues["Open"], utcnow()
    key_id = await db_session.scalar(select(ApiKey.id).where(ApiKey.user_id == agent.id))
    window = AgentSession(
        api_key_id=key_id,
        user_id=agent.id,
        issue_id=issue.id,
        client_type="mcp",
        client_name="claude-code",
        connection_hash="c" * 64,
        external_session_id="chat-reader",
        started_at=now - timedelta(hours=1),
        last_activity_at=now,
        tool_call_count=10,
    )
    db_session.add(window)
    await db_session.flush()
    calls = (
        ("resource_access", {"tool": "read_conversation", "ref": cw.item_ref, "passages": 9}),
        ("resource_access", {"tool": "conversation_people", "op": "list", "ref": cw.item_ref}),
        ("resource_access", {"tool": "conversation_requests", "op": "mark", "ref": cw.item_ref}),
        ("resource_access", {"tool": "show_meeting", "op": "show", "ref": GONE_MEETING.format(key=cw.key)}),
        ("resource_access", {"tool": "list_conversations", "op": "list"}),
        ("resource_access", {"tool": "conversation_report", "op": "report"}),
        (
            "api_request",
            _rest(cw, f"{MARKED}/passages/{{passage_number}}/request/", number=cw.number, passage_number=4),
        ),
        ("api_request", _rest(cw, f"{DISMISSED}/dismiss/", request_id=cw.ids["request"])),
        ("api_request", _rest(cw, STARTED)),
        ("issue_read", {"tool": "show_issue", "issue_ref": cw.ids["issue"]}),
    )
    for minute, (event, details) in enumerate(calls):
        db_session.add(
            SecurityAuditLog(
                event_type=event,
                user_id=agent.id,
                project_id=cw.world.project.id,
                agent_session_id=window.id,
                details={"source": "mcp"} | details,
                created_at=now - timedelta(minutes=30 - minute),
            )
        )
    db_session.add(
        Journal(
            issue_id=issue.id,
            project_id=cw.world.project.id,
            user_id=agent.id,
            agent_session_id=window.id,
            notes="Looked at the export",
            sequence=90,
            created_at=now - timedelta(minutes=5),
        )
    )
    built = await rebuild_read_model(db_session, agent, ["chat-reader"])
    await db_session.commit()
    cw.ids |= {"session": built["chat-reader"].id, "write": f"{cw.ids['issue']}#90"}
    return cw


def _rest(cw: ChatLeakWorld, route: str, **params: str | int) -> dict[str, Any]:
    """The details ``specivo.core.api_audit`` keeps of a write that succeeded."""
    assert ("POST", route) in served_paths()
    params = {"project_key": cw.key, **params}
    return {"source": "rest", "auth": "api_key", "method": "POST", "route": route, "status": 200, "params": params}


async def _told(client: AsyncClient, cw: ChatLeakWorld, who: str, surface: Surface) -> set[str]:
    """What of the chat and of the deleted meeting the surface tells *who*, who may open the session and the issue."""
    [reader] = [r for r in READERS if r.name == who]
    resp = await request(client, cw, reader, surface)
    if resp is None or resp.status_code != 200:
        pytest.fail(f"{surface.id} is not open to {who}: {resp}")
    body = as_read(resp.text)
    if missing := [step for step in NEUTRAL if step not in body]:
        pytest.fail(f"{surface.id} does not show {missing} to {who}: {body[:300]}")
    return {
        m for m in (*cw.forbidden, REDACTED, GONE_MEETING.format(key=cw.key), MARKED, DISMISSED, STARTED) if m in body
    }


@every_surface
async def test_an_administrator_sees_every_step(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld, surface: Surface
) -> None:
    every = {chats.item_ref, GONE_MEETING.format(key=chats.key), MARKED, DISMISSED, STARTED}
    assert every <= await _told(client, chats, "admin", surface)
    await _run(db_session, chats.removal())
    assert every <= await _told(client, chats, "admin", surface)


@every_surface
async def test_a_manager_sees_the_steps_in_a_chat_open_to_them(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld, surface: Surface
) -> None:
    await _run(db_session, chats.opening())
    told = await _told(client, chats, "manager", surface)
    assert {chats.item_ref, MARKED} <= told
    assert not {DISMISSED, STARTED, GONE_MEETING.format(key=chats.key)} & told


@pytest.mark.parametrize("deleted", [False, True], ids=["restricted", "deleted"])
@every_surface
async def test_a_manager_outside_is_not_told_of_the_chat(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld, surface: Surface, deleted: bool
) -> None:
    if deleted:
        await _run(db_session, chats.removal())
    assert await _told(client, chats, "manager", surface) == set()


async def test_the_trail_tool_tells_a_manager_outside_nothing_of_the_chat(
    db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    [manager] = [r for r in READERS if r.name == "manager"]
    args = {"op": "trail", "ref": chats.ids["write"]}
    said, failed = await answer(chats, db_session, manager, tool("specivo_agent_session"), args)
    if failed or any(step not in said for step in NEUTRAL):
        pytest.fail(f"not the trail that was expected: {said[:300]}")
    assert not [m for m in (*chats.forbidden, MARKED, DISMISSED, STARTED) if m in said]


async def _run(db: AsyncSession, changes: Sequence[UpdateBase]) -> None:
    for change in changes:
        await db.execute(change)
    await db.commit()
