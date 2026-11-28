"""Agent sessions read model: the live rows of new windows, issue marks and their links, rebuilds, cascades.

A new agent window without a client session id gets a "connection only" row
(its own root) with an ``origin`` connection; an API client window gets
none. Each mark is kept per window and issue and links the window's row to
the issue (``worked``, ``via_mark``); a repeated mark only moves the last
time and counts it. Moving an issue moves its links; deleting an issue, or
the API key behind a window, removes what hangs off them, and audit rows
stay. ``rebuild_window`` rebuilds a window's row and links from its marks.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import (
    AgentSessionMark,
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.auth import ApiKey
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.agent_session_service import CLIENT_TYPE_MCP, AgentSessionService, ClientInfo
from specivo.services.agent_work_session_service import PROJECTION_VERSION, AgentWorkSessionService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_sessions = AgentSessionService()
_svc = AgentWorkSessionService()
T0 = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)


@dataclass
class World:
    agent: User
    key: ApiKey
    project: Project
    other_project: Project
    issues: list[Issue]
    hidden: Issue


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> AsyncIterator[World]:
    status = StatusFactory.build(name="Aws Open")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Aws Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Aws Normal")
    project = ProjectFactory.build(key="AWSVIS", identifier="awsvis", is_public=False)
    other_project = ProjectFactory.build(key="AWSOTH", identifier="awsoth", is_public=False)
    hidden_project = ProjectFactory.build(key="AWSHID", identifier="awshid", is_public=False)
    agent = ServiceAccountFactory.build(login="aws_agent", status="active")
    db_session.add_all([tracker, priority, project, other_project, hidden_project, agent])
    await db_session.flush()

    role = Role(name="Aws Viewer", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add(role)
    await db_session.flush()
    for p in (project, other_project):
        member = Member(project_id=p.id, user_id=agent.id)
        db_session.add(member)
        await db_session.flush()
        db_session.add(MemberRole(member_id=member.id, role_id=role.id))

    def _issue(p: Project, subject: str) -> Issue:
        return IssueFactory.build(
            project_id=p.id,
            project_key=p.key,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=agent.id,
            subject=subject,
        )

    issues = [_issue(project, f"Aws issue {n}") for n in range(3)]
    hidden = _issue(hidden_project, "Aws hidden")
    db_session.add_all([*issues, hidden])
    await db_session.flush()
    key, _raw = await ApiKeyService().create_key(db_session, user_id=agent.id, name="aws-key")
    await db_session.commit()
    clear_role_cache(db_session)
    yield World(agent, key, project, other_project, issues, hidden)
    clear_role_cache(db_session)


async def _mcp_window(db: AsyncSession, w: World, connection: str = "aws-conn-1") -> AgentSession:
    return await _sessions.get_or_create_session(
        db,
        w.key.id,
        w.agent.id,
        client=ClientInfo("claude-code", "2.1.0"),
        connection=connection,
        client_type=CLIENT_TYPE_MCP,
    )


async def _rows(db: AsyncSession, agent_session_id: int) -> list[AgentWorkSession]:
    stmt = (
        select(AgentWorkSession)
        .where(AgentWorkSession.origin_session_id == agent_session_id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _links(db: AsyncSession, work_session_id: int) -> list[AgentWorkSessionIssue]:
    stmt = (
        select(AgentWorkSessionIssue)
        .where(AgentWorkSessionIssue.work_session_id == work_session_id)
        .order_by(AgentWorkSessionIssue.issue_id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _marks(db: AsyncSession, agent_session_id: int) -> list[AgentSessionMark]:
    stmt = (
        select(AgentSessionMark)
        .where(AgentSessionMark.agent_session_id == agent_session_id)
        .order_by(AgentSessionMark.issue_id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# Live rows of new windows
# ---------------------------------------------------------------------------


async def test_a_new_agent_window_gets_a_connection_only_row(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)

    [row] = await _rows(db_session, window.id)
    assert row.identity == "connection"
    assert row.external_session_id is None and row.thread is None and row.thread_kind == "main"
    assert row.root_id == row.id and row.parent_id is None
    assert (row.user_id, row.client_name, row.client_version) == (world.agent.id, "claude-code", "2.1.0")
    assert row.started_at == window.started_at
    assert row.last_activity_at == row.tree_last_activity_at == window.last_activity_at
    assert row.projection_version == PROJECTION_VERSION
    assert (row.step_count, row.steps_basis, row.child_count) == (0, "none", 0)
    connections = (
        await db_session.execute(
            select(AgentWorkSessionConnection).where(AgentWorkSessionConnection.work_session_id == row.id)
        )
    ).scalars()
    assert [(c.agent_session_id, c.match, c.evidence) for c in connections] == [(window.id, "origin", 0)]


async def test_further_calls_on_the_window_write_no_row(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    again = await _mcp_window(db_session, world)

    assert again.id == window.id
    assert len(await _rows(db_session, window.id)) == 1
    # Opening it again is a no-op too.
    await _svc.open_connection_row(db_session, window)
    assert len(await _rows(db_session, window.id)) == 1


async def test_an_api_client_window_gets_no_row(db_session: AsyncSession, world: World) -> None:
    window = await _sessions.get_or_create_session(db_session, world.key.id, world.agent.id, user_agent="curl/8.5")

    assert window.client_kind == "api"
    assert await _rows(db_session, window.id) == []
    assert await _svc.rebuild_window(db_session, window.id) is None
    assert await _rows(db_session, window.id) == []


async def test_an_api_window_raised_to_agent_gets_its_row(db_session: AsyncSession, world: World) -> None:
    window = await _sessions.get_or_create_session(db_session, world.key.id, world.agent.id, user_agent="curl/8.5")
    assert await _rows(db_session, window.id) == []

    raised = await _sessions.get_or_create_session(
        db_session, world.key.id, world.agent.id, user_agent="claude-code/2.1.0"
    )

    assert raised.id == window.id and raised.client_kind == "agent"
    assert len(await _rows(db_session, window.id)) == 1


async def test_a_window_with_a_client_session_id_gets_no_connection_only_row(
    db_session: AsyncSession, world: World
) -> None:
    window = await _sessions.get_or_create_session(
        db_session, world.key.id, world.agent.id, user_agent="python-httpx/0.28", external_id="aws-run-1"
    )

    assert window.external_session_id == "aws-run-1"
    assert await _rows(db_session, window.id) == []


async def test_the_schema_refuses_a_row_with_two_identities(db_session: AsyncSession, world: World) -> None:
    from sqlalchemy.exc import IntegrityError

    window = await _mcp_window(db_session, world)
    [row] = await _rows(db_session, window.id)
    savepoint = await db_session.begin_nested()
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text("UPDATE agent_work_sessions SET external_session_id = 'x' WHERE id = :id"), {"id": row.id}
        )
    await savepoint.rollback()


# ---------------------------------------------------------------------------
# Marks and their links
# ---------------------------------------------------------------------------


async def test_three_marks_give_three_marks_and_three_worked_links(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    for issue in world.issues:
        assert await _sessions.record_issue(db_session, window.id, world.agent, issue)

    marks = await _marks(db_session, window.id)
    assert [m.issue_id for m in marks] == sorted(i.id for i in world.issues)
    assert all(m.mark_count == 1 and m.first_marked_at == m.last_marked_at for m in marks)
    [row] = await _rows(db_session, window.id)
    links = await _links(db_session, row.id)
    assert [link.issue_id for link in links] == sorted(i.id for i in world.issues)
    for link in links:
        assert (link.role, link.via_mark, link.via_usage, link.via_activity) == ("worked", True, False, False)
        assert (link.project_id, link.root_id, link.step_count) == (world.project.id, row.id, 0)
    # The window's current issue is still the last one marked.
    assert window.issue_id == world.issues[-1].id


async def test_marking_an_issue_again_only_moves_the_last_time_and_the_count(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)
    issue = world.issues[0]
    await _svc.record_mark(db_session, window.id, issue, at=T0)
    await _svc.record_mark(db_session, window.id, issue, at=T0 + timedelta(minutes=30))

    [mark] = await _marks(db_session, window.id)
    assert (mark.first_marked_at, mark.last_marked_at, mark.mark_count) == (T0, T0 + timedelta(minutes=30), 2)
    [row] = await _rows(db_session, window.id)
    [link] = await _links(db_session, row.id)
    assert (link.first_at, link.last_at) == (T0, T0 + timedelta(minutes=30))


async def test_an_issue_the_account_cannot_see_records_no_mark_and_no_link(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)

    assert not await _sessions.record_issue(db_session, window.id, world.agent, world.hidden)

    assert await _marks(db_session, window.id) == []
    [row] = await _rows(db_session, window.id)
    assert await _links(db_session, row.id) == []


async def test_a_mark_of_a_window_without_a_row_is_kept_without_a_link(db_session: AsyncSession, world: World) -> None:
    window = await _sessions.get_or_create_session(db_session, world.key.id, world.agent.id, user_agent="curl/8.5")

    assert await _sessions.record_issue(db_session, window.id, world.agent, world.issues[0])

    assert [m.issue_id for m in await _marks(db_session, window.id)] == [world.issues[0].id]
    count = await db_session.scalar(select(func.count()).select_from(AgentWorkSessionIssue))
    assert count == 0


async def test_a_mark_links_the_row_the_window_was_matched_to(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    [own] = await _rows(db_session, window.id)
    matched = AgentWorkSession(
        id=await db_session.scalar(select(func.nextval("agent_work_sessions_id_seq"))),
        user_id=world.agent.id,
        external_session_id="aws-client-session",
        identity="reporter",
        started_at=T0,
        last_activity_at=T0,
        tree_last_activity_at=T0,
        projection_version=PROJECTION_VERSION,
    )
    matched.root_id = matched.id
    db_session.add(matched)
    await db_session.flush()
    db_session.add(AgentWorkSessionConnection(work_session_id=matched.id, agent_session_id=window.id, match="marks"))
    await db_session.flush()

    await _svc.record_mark(db_session, window.id, world.issues[0])

    assert [link.issue_id for link in await _links(db_session, matched.id)] == [world.issues[0].id]
    assert await _links(db_session, own.id) == []


async def test_folding_a_window_into_another_keeps_its_marks(db_session: AsyncSession, world: World) -> None:
    a = await _mcp_window(db_session, world, "aws-conn-a")
    b = await _mcp_window(db_session, world, "aws-conn-b")
    await _svc.record_mark(db_session, a.id, world.issues[0], at=T0)
    await _svc.record_mark(db_session, b.id, world.issues[0], at=T0 + timedelta(hours=1))
    await _svc.record_mark(db_session, b.id, world.issues[1], at=T0 + timedelta(hours=1))

    await _svc.move_marks(db_session, b.id, a.id)

    marks = {m.issue_id: m for m in await _marks(db_session, a.id)}
    first = marks[world.issues[0].id]
    assert (first.first_marked_at, first.last_marked_at, first.mark_count) == (T0, T0 + timedelta(hours=1), 2)
    assert marks[world.issues[1].id].mark_count == 1


# ---------------------------------------------------------------------------
# Issue move and deletion
# ---------------------------------------------------------------------------


async def test_moving_an_issue_moves_its_links(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    issue = world.issues[0]
    await _sessions.record_issue(db_session, window.id, world.agent, issue)

    await IssueService().move(db_session, issue, world.other_project, world.agent)

    [row] = await _rows(db_session, window.id)
    [link] = await _links(db_session, row.id)
    assert link.project_id == world.other_project.id


async def test_deleting_an_issue_removes_its_marks_and_links(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    for issue in world.issues[:2]:
        await _sessions.record_issue(db_session, window.id, world.agent, issue)
    gone = world.issues[0]

    await db_session.execute(delete(Issue).where(Issue.id == gone.id))

    assert [m.issue_id for m in await _marks(db_session, window.id)] == [world.issues[1].id]
    [row] = await _rows(db_session, window.id)
    assert [link.issue_id for link in await _links(db_session, row.id)] == [world.issues[1].id]


async def test_deleting_the_api_key_removes_the_windows_rows_and_keeps_audit_rows(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)
    await _sessions.record_issue(db_session, window.id, world.agent, world.issues[0])
    [row] = await _rows(db_session, window.id)
    audit = SecurityAuditLog(
        event_type="mcp_tool_call", user_id=world.agent.id, agent_session_id=window.id, details={"source": "mcp"}
    )
    db_session.add(audit)
    await db_session.flush()
    audit_id = audit.id

    await db_session.execute(delete(ApiKey).where(ApiKey.id == world.key.id))

    counts = [
        select(func.count()).select_from(AgentSession).where(AgentSession.id == window.id),
        select(func.count()).select_from(AgentWorkSession).where(AgentWorkSession.id == row.id),
        select(func.count())
        .select_from(AgentWorkSessionConnection)
        .where(AgentWorkSessionConnection.agent_session_id == window.id),
        select(func.count()).select_from(AgentWorkSessionIssue).where(AgentWorkSessionIssue.work_session_id == row.id),
    ]
    for stmt in counts:
        assert await db_session.scalar(stmt) == 0
    assert await _marks(db_session, window.id) == []
    kept = await db_session.scalar(select(SecurityAuditLog.agent_session_id).where(SecurityAuditLog.id == audit_id))
    assert kept == window.id


async def test_deleting_a_root_removes_its_tree(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    [root] = await _rows(db_session, window.id)
    parent = AgentWorkSession(
        id=await db_session.scalar(select(func.nextval("agent_work_sessions_id_seq"))),
        user_id=world.agent.id,
        external_session_id="aws-tree",
        identity="reporter",
        started_at=T0,
        last_activity_at=T0,
        tree_last_activity_at=T0,
        projection_version=PROJECTION_VERSION,
    )
    parent.root_id = parent.id
    db_session.add(parent)
    await db_session.flush()
    child = AgentWorkSession(
        user_id=world.agent.id,
        external_session_id="aws-tree",
        thread="t1",
        thread_kind="subagent",
        identity="reporter",
        parent_id=parent.id,
        root_id=parent.id,
        started_at=T0,
        last_activity_at=T0,
        tree_last_activity_at=T0,
        projection_version=PROJECTION_VERSION,
    )
    db_session.add(child)
    await db_session.flush()
    child_id = child.id

    await db_session.execute(delete(AgentWorkSession).where(AgentWorkSession.id == parent.id))

    assert await db_session.scalar(select(func.count()).where(AgentWorkSession.id == child_id)) == 0
    # Another tree is untouched.
    assert [r.id for r in await _rows(db_session, window.id)] == [root.id]


# ---------------------------------------------------------------------------
# rebuild_window
# ---------------------------------------------------------------------------


async def test_rebuild_window_builds_the_row_and_links_from_marks(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    await _svc.record_mark(db_session, window.id, world.issues[0], at=window.started_at - timedelta(minutes=5))
    await _svc.record_mark(db_session, window.id, world.issues[1], at=window.last_activity_at + timedelta(minutes=5))
    [before] = await _rows(db_session, window.id)
    # The row is gone (or was never written): the rebuild makes it again from the window and its marks.
    await db_session.execute(delete(AgentWorkSession).where(AgentWorkSession.id == before.id))

    row = await _svc.rebuild_window(db_session, window.id)

    assert row is not None and row.id != before.id and row.root_id == row.id
    assert row.started_at == window.started_at - timedelta(minutes=5)
    assert row.last_activity_at == row.tree_last_activity_at == window.last_activity_at + timedelta(minutes=5)
    links = await _links(db_session, row.id)
    assert [(link.issue_id, link.role, link.via_mark) for link in links] == [
        (world.issues[0].id, "worked", True),
        (world.issues[1].id, "worked", True),
    ]
    connections = (
        await db_session.execute(
            select(AgentWorkSessionConnection.match).where(AgentWorkSessionConnection.work_session_id == row.id)
        )
    ).scalars()
    assert list(connections) == ["origin"]


async def test_rebuild_window_keeps_the_id_drops_stale_links_and_fixes_changed_ones(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)
    for issue in world.issues[:2]:
        await _svc.record_mark(db_session, window.id, issue, at=window.started_at)
    [row] = await _rows(db_session, window.id)
    # A link no mark names, and a link whose time is off.
    db_session.add(
        AgentWorkSessionIssue(
            work_session_id=row.id,
            root_id=row.id,
            project_id=world.project.id,
            issue_id=world.issues[2].id,
            role="worked",
            via_mark=True,
            first_at=T0,
            last_at=T0,
        )
    )
    await db_session.execute(
        text("UPDATE agent_work_session_issues SET first_at = :t, last_at = :t WHERE work_session_id = :id"),
        {"t": T0 - timedelta(days=1), "id": row.id},
    )

    rebuilt = await _svc.rebuild_window(db_session, window.id)

    assert rebuilt is not None and rebuilt.id == row.id
    links = await _links(db_session, row.id)
    assert [link.issue_id for link in links] == [world.issues[0].id, world.issues[1].id]
    assert all(link.first_at == link.last_at == window.started_at for link in links)


async def test_rebuild_window_writes_nothing_when_nothing_changed(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    await _svc.record_mark(db_session, window.id, world.issues[0], at=window.started_at)
    await _svc.rebuild_window(db_session, window.id)

    statements: list[str] = []

    def _record(conn, cursor, statement, *args) -> None:
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    engine = db_session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", _record)
    try:
        await _svc.rebuild_window(db_session, window.id)
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert set(statements) <= {"SELECT"}, statements


async def test_rebuild_window_leaves_matched_and_declared_windows_alone(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    [row] = await _rows(db_session, window.id)
    other = AgentWorkSession(
        id=await db_session.scalar(select(func.nextval("agent_work_sessions_id_seq"))),
        user_id=world.agent.id,
        external_session_id="aws-matched",
        identity="reporter",
        started_at=T0,
        last_activity_at=T0,
        tree_last_activity_at=T0,
        projection_version=PROJECTION_VERSION,
    )
    other.root_id = other.id
    db_session.add(other)
    await db_session.flush()
    db_session.add(AgentWorkSessionConnection(work_session_id=other.id, agent_session_id=window.id, match="marks"))
    await db_session.flush()

    assert await _svc.rebuild_window(db_session, window.id) is None
    assert [r.id for r in await _rows(db_session, window.id)] == [row.id]

    declared = await _sessions.get_or_create_session(
        db_session, world.key.id, world.agent.id, user_agent="claude-code/2.1.0", external_id="aws-declared"
    )
    assert await _svc.rebuild_window(db_session, declared.id) is None
    assert await _rows(db_session, declared.id) == []
    assert await _svc.rebuild_window(db_session, 10_000_000) is None


# ---------------------------------------------------------------------------
# Two concurrent marks of one issue (committed data, separate connections)
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_two_concurrent_marks_of_one_issue_make_one_mark_and_one_link(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as setup:
        status = StatusFactory.build(name="Aws Race Open")
        setup.add(status)
        await setup.flush()
        tracker = TrackerFactory.build(name="Aws Race Task", default_status_id=status.id)
        priority = PriorityFactory.build(name="Aws Race Normal")
        project = ProjectFactory.build(key="AWSRACE", identifier="awsrace")
        agent = ServiceAccountFactory.build(login="aws_race_agent", status="active")
        setup.add_all([tracker, priority, project, agent])
        await setup.flush()
        issue = IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=agent.id,
            subject="Aws race",
        )
        setup.add(issue)
        await setup.flush()
        key, _raw = await ApiKeyService().create_key(setup, user_id=agent.id, name="aws-race-key")
        window = await AgentSessionService().get_or_create_session(
            setup, key.id, agent.id, client=ClientInfo("claude-code", "2.1.0"), connection="aws-race", client_type="mcp"
        )
        await setup.commit()
    try:

        async def _mark(at: datetime) -> None:
            async with factory() as s:
                await _svc.record_mark(s, window.id, issue, at=at)
                await asyncio.sleep(0.05)
                await s.commit()

        await asyncio.gather(_mark(T0), _mark(T0 + timedelta(minutes=1)))

        async with factory() as check:
            [mark] = (
                (await check.execute(select(AgentSessionMark).where(AgentSessionMark.agent_session_id == window.id)))
                .scalars()
                .all()
            )
            assert (mark.mark_count, mark.first_marked_at, mark.last_marked_at) == (2, T0, T0 + timedelta(minutes=1))
            links = (
                (await check.execute(select(AgentWorkSessionIssue).where(AgentWorkSessionIssue.issue_id == issue.id)))
                .scalars()
                .all()
            )
            assert len(links) == 1
    finally:
        async with factory() as cleanup:
            await cleanup.execute(delete(Issue).where(Issue.id == issue.id))
            await cleanup.execute(delete(ApiKey).where(ApiKey.id == key.id))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(User).where(User.id == agent.id))
            await cleanup.execute(delete(Tracker).where(Tracker.id == tracker.id))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == priority.id))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == status.id))
            await cleanup.commit()


async def test_marks_work_under_a_generic_plan(db_session: AsyncSession, world: World) -> None:
    """The upserts' conflict targets match the index under a cached generic plan (no bound constants)."""
    await db_session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    window = await _mcp_window(db_session, world)
    for n in range(7):
        await _svc.record_mark(db_session, window.id, world.issues[n % 3], at=T0 + timedelta(minutes=n))
    await _svc.rebuild_window(db_session, window.id)

    [row] = await _rows(db_session, window.id)
    assert len(await _links(db_session, row.id)) == 3
    assert sum(m.mark_count for m in await _marks(db_session, window.id)) == 7


async def test_rebuild_after_an_issue_move_keeps_the_moved_link(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    issue = world.issues[0]
    await _sessions.record_issue(db_session, window.id, world.agent, issue)
    [row] = await _rows(db_session, window.id)
    [before] = await _links(db_session, row.id)
    await IssueService().move(db_session, issue, world.other_project, world.agent)

    await _svc.rebuild_window(db_session, window.id)

    [after] = await _links(db_session, row.id)
    assert (after.id, after.project_id) == (before.id, world.other_project.id)


# ---------------------------------------------------------------------------
# A window that declares its client session id
# ---------------------------------------------------------------------------


async def test_declaring_a_client_session_turns_the_row_into_its_declared_row(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)
    await _sessions.record_issue(db_session, window.id, world.agent, world.issues[0])
    [row] = await _rows(db_session, window.id)

    assert await _sessions.set_external(db_session, window.id, world.agent, "aws-declared-run", None)

    assert await _rows(db_session, window.id) == []
    declared = await db_session.get(AgentWorkSession, row.id, populate_existing=True)
    assert declared is not None
    assert (declared.identity, declared.external_session_id, declared.origin_session_id) == (
        "declared",
        "aws-declared-run",
        None,
    )
    assert [link.issue_id for link in await _links(db_session, row.id)] == [world.issues[0].id]
    match = await db_session.scalar(
        select(AgentWorkSessionConnection.match).where(AgentWorkSessionConnection.agent_session_id == window.id)
    )
    assert match == "declared"
    # Later marks link the declared row.
    await _sessions.record_issue(db_session, window.id, world.agent, world.issues[1])
    assert len(await _links(db_session, row.id)) == 2


async def test_declaring_a_client_session_that_has_a_row_joins_it(db_session: AsyncSession, world: World) -> None:
    first = await _mcp_window(db_session, world, "aws-conn-first")
    await _sessions.set_external(db_session, first.id, world.agent, "aws-shared-run", None)
    [declared_id] = (
        (
            await db_session.execute(
                select(AgentWorkSession.id).where(AgentWorkSession.external_session_id == "aws-shared-run")
            )
        )
        .scalars()
        .all()
    )
    second = await _mcp_window(db_session, world, "aws-conn-second")
    [own] = await _rows(db_session, second.id)

    await _sessions.set_external(db_session, second.id, world.agent, "aws-shared-run", None)

    assert await db_session.get(AgentWorkSession, own.id, populate_existing=True) is None
    connections = (
        await db_session.execute(
            select(AgentWorkSessionConnection.agent_session_id, AgentWorkSessionConnection.match)
            .where(AgentWorkSessionConnection.work_session_id == declared_id)
            .order_by(AgentWorkSessionConnection.agent_session_id)
        )
    ).all()
    assert [tuple(c) for c in connections] == [(first.id, "declared"), (second.id, "declared")]
