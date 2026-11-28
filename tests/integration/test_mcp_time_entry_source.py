"""Time written over MCP is marked ``mcp`` with the call's API key and agent session.

``specivo_log_time`` and ``specivo_timer`` (stop, and start replacing a running
timer) write entries; the tool session helper publishes the key and the agent
session in context variables, which these tests set the same way. A timer
started over MCP and stopped elsewhere is the stopping writer's (see
``test_time_entry_source.py``).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.client_context import agent_session_id_var, mcp_api_key_id_var, mcp_client_var
from specivo.mcp.tools import _log_time, _timer
from specivo.models.agent_session import AgentSession
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.time_entry import ActiveTimer, TimeEntry
from specivo.services.agent_session_service import ClientInfo
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> dict:
    db = db_session
    status = StatusFactory.build(name="Mts Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Mts Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Mts Normal")
    activity = TimeEntryActivityFactory.build(name="Mts Development", is_default=True)
    project = ProjectFactory.build(key="MTSRC", identifier="mtsrc", is_public=False)
    role = Role(name="Mts Logger", permissions=["view_issues", "log_time", "view_time_entries"], builtin=0)
    user = UserFactory.build(login="mts_pat", status="active")
    db.add_all([tracker, priority, activity, project, role, user])
    await db.flush()
    member = Member(project_id=project.id, user_id=user.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=user.id,
        subject="Mts wire the relay",
    )
    db.add(issue)
    key, _raw = await ApiKeyService().create_key(session=db, user_id=user.id, name="mts-agent")
    agent_session = AgentSession(
        api_key_id=key.id, user_id=user.id, client_type="mcp", client_name="claude-code", connection_hash="c" * 64
    )
    db.add(agent_session)
    await db.commit()
    clear_role_cache(db)
    return {
        "project": project,
        "issue": issue,
        "activity": activity,
        "user": user,
        "key_id": key.id,
        "session_id": agent_session.id,
    }


@pytest.fixture
def in_tool_call(world: dict) -> Iterator[None]:
    """The context variables the MCP tool session helper sets for a tool call."""
    tokens = (
        mcp_api_key_id_var.set(world["key_id"]),
        agent_session_id_var.set(world["session_id"]),
        mcp_client_var.set(ClientInfo("claude-code", "2.1.0")),
    )
    yield
    mcp_client_var.reset(tokens[2])
    agent_session_id_var.reset(tokens[1])
    mcp_api_key_id_var.reset(tokens[0])


async def _only_entry(db: AsyncSession, world: dict) -> TimeEntry:
    stmt = select(TimeEntry).where(TimeEntry.user_id == world["user"].id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


@pytest.mark.usefixtures("in_tool_call")
async def test_log_time_is_mcp_with_the_key_and_the_session(db_session: AsyncSession, world: dict) -> None:
    result = await _log_time(
        db_session,
        world["user"],
        world["project"].key,
        Decimal("1.25"),
        world["activity"].id,
        issue_ref=world["issue"].display_key,
    )
    entry = await _only_entry(db_session, world)
    assert (entry.source, entry.api_key_id, entry.agent_session_id) == ("mcp", world["key_id"], world["session_id"])
    assert "Logged 1.25h" in result
    assert "Source: mcp (claude-code)" in result


@pytest.mark.usefixtures("in_tool_call")
async def test_timer_stop_over_mcp_is_mcp(db_session: AsyncSession, world: dict) -> None:
    db_session.add(
        ActiveTimer(
            user_id=world["user"].id,
            project_id=world["project"].id,
            issue_id=world["issue"].id,
            started_at=datetime.now(UTC) - timedelta(minutes=45),
        )
    )
    await db_session.commit()
    result = await _timer(db_session, world["user"], "stop")
    entry = await _only_entry(db_session, world)
    assert (entry.source, entry.api_key_id, entry.agent_session_id) == ("mcp", world["key_id"], world["session_id"])
    assert "Source: mcp" in result


@pytest.mark.usefixtures("in_tool_call")
async def test_timer_start_over_mcp_logs_the_replaced_timer_as_mcp(db_session: AsyncSession, world: dict) -> None:
    db_session.add(
        ActiveTimer(
            user_id=world["user"].id,
            project_id=world["project"].id,
            issue_id=world["issue"].id,
            started_at=datetime.now(UTC) - timedelta(minutes=20),
        )
    )
    await db_session.commit()
    await _timer(db_session, world["user"], "start", issue_ref=world["issue"].display_key)
    entry = await _only_entry(db_session, world)
    assert (entry.source, entry.agent_session_id) == ("mcp", world["session_id"])


async def test_log_time_outside_a_tracked_call_is_still_mcp(db_session: AsyncSession, world: dict) -> None:
    """Without a key or session in context (an in-process client) the source is still ``mcp``."""
    await _log_time(db_session, world["user"], world["project"].key, Decimal(1), world["activity"].id)
    entry = await _only_entry(db_session, world)
    assert (entry.source, entry.api_key_id, entry.agent_session_id) == ("mcp", None, None)
