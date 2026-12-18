"""``specivo_log_ai_usage`` by an agent acting for a person.

World: ``on_behalf_ai_usage_world``, plus ``log_ai_usage_for_others`` in
``home`` for every agent and for Mia. Authenticated by API key as a real
client is: an agent whose person may not log the usage gets a tool error,
nothing is stored and the refusal is audited; an agent for a person who may,
an autonomous agent and people with their own keys keep working.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.ai_usage import specivo_log_ai_usage
from specivo.models.agent_session import AgentSession
from specivo.models.ai_usage_entry import AiUsageEntry
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_ai_usage_world import REFUSED, World, build_world, grant
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

AGENTS = ("for_mia", "for_leo", "for_vic", "for_oli", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "OBLM")
    for who in (*AGENTS, "mia"):
        await grant(db_session, w, who, w.project, ["log_ai_usage_for_others"])
    return w


async def _log(w: World, who: str, **kw: Any) -> str:
    key = w.keys.get(who) or w.person_keys[who]
    values: dict[str, Any] = {
        "tool": "claude-code",
        "model": "lab-model-1",
        "input_tokens": 1000,
        "output_tokens": 100,
        "usage_date": "2026-03-10",
        "project_key": w.project.key,
    } | kw
    token = mcp_raw_key_var.set(key)
    try:
        return await specivo_log_ai_usage(**values)
    finally:
        mcp_raw_key_var.reset(token)


async def _reported_by(db: AsyncSession, w: World, who: str) -> int:
    stmt = select(func.count()).select_from(AiUsageEntry).where(AiUsageEntry.reporter_user_id == w.user(who).id)
    return int(await db.scalar(stmt) or 0)


async def _refused(db: AsyncSession, w: World, who: str, *, hidden: bool = False, **kw: Any) -> None:
    """The call fails, stores nothing, and is audited; or, *hidden*, answers like a missing issue."""
    with pytest.raises(ToolError) as exc:
        await _log(w, who, **kw)
    # The failed call rolled the shared session back: load the world's rows again.
    for row in (w.project, *w.users.values()):
        await db.refresh(row)
    message = str(exc.value)
    assert ("not found" if hidden else "may not make this change") in message, message
    assert "Seed" not in message
    assert await _reported_by(db, w, who) == 0
    if hidden:
        return
    rows = await refusals(db, w.user(who))
    assert rows and {row.details["reason"] for row in rows} == {REFUSED}


async def test_own_usage_is_refused_when_the_person_may_not_log(db_session: AsyncSession, world: World) -> None:
    await _refused(db_session, world, "for_vic")


async def test_own_usage_on_an_issue_the_person_cannot_see_is_hidden(db_session: AsyncSession, world: World) -> None:
    await _refused(db_session, world, "for_oli", hidden=True, issue_ref=world.seed_key)


async def test_usage_stays_unassigned_when_the_person_cannot_see_the_session_issue(
    db_session: AsyncSession, world: World
) -> None:
    agent = world.user("for_oli")
    await _log(world, "for_oli", project_key=None)
    session_query = select(AgentSession).where(AgentSession.user_id == agent.id)
    session = (await db_session.scalars(session_query)).one()
    session.issue_id = world.seed_id
    await db_session.commit()

    text = await _log(world, "for_oli", project_key=None, idempotency_key="hidden-session-issue")

    assert "unassigned" in text
    assert world.seed_key not in text
    entry_query = select(AiUsageEntry).where(
        AiUsageEntry.reporter_user_id == agent.id, AiUsageEntry.idempotency_key == "hidden-session-issue"
    )
    entry = (await db_session.scalars(entry_query)).one()
    assert (entry.project_id, entry.issue_id) == (None, None)
    await db_session.refresh(session)
    assert session.issue_id == world.seed_id
    assert await refusals(db_session, agent) == []


async def test_usage_for_somebody_else_needs_the_persons_right(db_session: AsyncSession, world: World) -> None:
    await _refused(db_session, world, "for_leo", on_behalf_of=world.user("mia").login)


@pytest.mark.parametrize("who", ["for_mia", "loner", "mia"])
async def test_logging_works_for_a_person_who_may_an_autonomous_agent_and_a_person(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await _log(w, who, issue_ref=w.seed_key, on_behalf_of=w.user("leo").login)
    stmt = select(AiUsageEntry).where(AiUsageEntry.reporter_user_id == w.user(who).id)
    entry = await db_session.scalar(stmt)
    assert entry is not None and entry.user_id == w.user("leo").id and entry.issue_id == w.seed_id
    assert await refusals(db_session, w.user(who)) == []
