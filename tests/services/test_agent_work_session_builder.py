"""Agent sessions read model: building a client session's rows and links from reporter data and windows.

``AgentWorkSessionService.rebuild`` turns one client session's usage entries,
work activity rows and declaring windows into one main row and one row per
subagent thread, links each row to the issues it worked on, resolves the
parent client session and keeps the tree fields of the roots. A rebuild that
finds nothing to change writes nothing; another account's data is never read.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import (
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.auth import ApiKey
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.agent_session_service import CLIENT_TYPE_MCP, AgentSessionService, ClientInfo
from specivo.services.agent_work_session_rebuilds import pending_rebuilds
from specivo.services.agent_work_session_service import PROJECTION_VERSION, AgentWorkSessionService
from specivo.services.ai_usage_service import AiUsageService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = AgentWorkSessionService()
_sessions = AgentSessionService()
DAY = date(2026, 11, 27)
T0 = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
SESSION = "awb-session-1"


@dataclass
class World:
    agent: User
    other: User
    admin: User
    key: ApiKey
    project: Project
    issues: list[Issue]
    active: IssueStatus


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> AsyncIterator[World]:
    status = StatusFactory.build(name="Awb Open")
    active = StatusFactory.build(name="Awb In Progress")
    db_session.add_all([status, active])
    await db_session.flush()
    tracker = TrackerFactory.build(name="Awb Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Awb Normal")
    project = ProjectFactory.build(key="AWBVIS", identifier="awbvis", is_public=False)
    agent = ServiceAccountFactory.build(login="awb_agent", status="active")
    other = ServiceAccountFactory.build(login="awb_other", status="active")
    admin = UserFactory.build(login="awb_admin", status="active", is_admin=True)
    db_session.add_all([tracker, priority, project, agent, other, admin])
    await db_session.flush()
    role = Role(
        name="Awb Reporter",
        permissions=["view_issues", "log_ai_usage", "view_ai_usage"],
        builtin=0,
        issues_visibility="default",
    )
    db_session.add(role)
    await db_session.flush()
    for user in (agent, other):
        member = Member(project_id=project.id, user_id=user.id)
        db_session.add(member)
        await db_session.flush()
        db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    issues = [
        IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=agent.id,
            subject=f"Awb issue {n}",
        )
        for n in range(3)
    ]
    db_session.add_all(issues)
    await db_session.flush()
    key, _raw = await ApiKeyService().create_key(db_session, user_id=agent.id, name="awb-key")
    await db_session.commit()
    clear_role_cache(db_session)
    yield World(agent, other, admin, key, project, issues, active)
    clear_role_cache(db_session)


# ---------------------------------------------------------------------------
# Source helpers
# ---------------------------------------------------------------------------


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _span(start_min: int, end_min: int, category: str = "edit") -> list[str]:
    return [_iso(T0 + timedelta(minutes=start_min)), _iso(T0 + timedelta(minutes=end_min)), category]


async def _entry(
    db: AsyncSession,
    w: World,
    issue: Issue | None,
    *,
    session_id: str = SESSION,
    user: User | None = None,
    model: str = "lab-model-1",
    day: date = DAY,
    start_min: int = 0,
    end_min: int = 60,
    parent: str | None = None,
    project: Project | None = None,
) -> AiUsageEntry:
    user = user or w.agent
    entry = AiUsageEntry(
        project_id=(project or w.project).id if issue is not None or project is not None else None,
        issue_id=issue.id if issue is not None else None,
        user_id=user.id,
        reporter_user_id=user.id,
        source="manual",
        attribution_method="explicit",
        tool_slug="claude-code",
        provider="testlab",
        model=model,
        usage_date=day,
        started_at=T0 + timedelta(minutes=start_min),
        ended_at=T0 + timedelta(minutes=end_min),
        request_count=1,
        input=1000,
        output=100,
        cost_type="api",
        priced_at=datetime(day.year, day.month, day.day, tzinfo=UTC),
        marginal_amount=Decimal("0.10"),
        marginal_currency="USD",
        api_equivalent_amount=Decimal("0.10"),
        api_equivalent_currency="USD",
        cost_basis="calculated",
        external_session_id=session_id,
        parent_session_id=parent,
    )
    db.add(entry)
    await db.flush()
    return entry


async def _activity(
    db: AsyncSession,
    entry: AiUsageEntry,
    *,
    thread: str | None = None,
    kind: str = "main",
    timeline: list[list[str]] | None = None,
    level: str = "counts",
    agent_type: str | None = None,
    cleared: bool = False,
) -> AgentWorkActivity:
    key = hashlib.sha256(f"{entry.id}|{thread}|{kind}".encode()).hexdigest()
    row = AgentWorkActivity(
        user_id=entry.user_id,
        reporter_user_id=entry.reporter_user_id,
        idempotency_key=key,
        usage_entry_id=entry.id,
        tool_slug=entry.tool_slug,
        external_session_id=entry.external_session_id,
        thread=thread,
        thread_kind=kind,
        usage_date=entry.usage_date,
        level=level,
        activity_version=1,
        categories={} if cleared else {"edit": {"count": 3, "seconds": 120}},
        timeline=[] if cleared else (timeline or [_span(5, 10)]),
        details={"agent_type": agent_type} if agent_type else {},
        files_changed=0 if cleared else 1,
    )
    db.add(row)
    await db.flush()
    return row


async def _rows(db: AsyncSession, user: User, session_id: str = SESSION) -> dict[str | None, AgentWorkSession]:
    result = await db.execute(
        select(AgentWorkSession)
        .where(AgentWorkSession.user_id == user.id, AgentWorkSession.external_session_id == session_id)
        .execution_options(populate_existing=True)
    )
    return {row.thread: row for row in result.scalars().all()}


async def _links(db: AsyncSession, row: AgentWorkSession) -> dict[int | None, AgentWorkSessionIssue]:
    result = await db.execute(
        select(AgentWorkSessionIssue)
        .where(AgentWorkSessionIssue.work_session_id == row.id)
        .execution_options(populate_existing=True)
    )
    return {link.issue_id: link for link in result.scalars().all()}


def _flags(link: AgentWorkSessionIssue) -> tuple[str, bool, bool, bool]:
    return (link.role, link.via_usage, link.via_activity, link.via_mark)


@contextmanager
def _statements(db: AsyncSession) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        seen.append(statement)

    engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _is_write(statement: str) -> bool:
    text_ = statement.lstrip().upper()
    head = text_.split()[0]
    if head == "WITH":  # a CTE statement writes when it inserts, updates or deletes
        return any(word in text_ for word in ("INSERT INTO ", "UPDATE ", "DELETE FROM "))
    return head in {"INSERT", "UPDATE", "DELETE"}


def _reads(statements: list[str]) -> list[str]:
    return [
        s
        for s in statements
        if s.lstrip().upper().split()[0] in {"SELECT", "WITH"} and not _is_write(s) and "pg_advisory_xact_lock" not in s
    ]


def _writes(statements: list[str]) -> list[str]:
    return [s for s in statements if _is_write(s)]


async def _subagent_session(db: AsyncSession, w: World) -> dict[str, Any]:
    """A main thread and three subagents over two issues; subagent ``s3`` at level ``names``."""
    on_0 = await _entry(db, w, w.issues[0], start_min=0, end_min=60)
    on_1 = await _entry(db, w, w.issues[1], start_min=60, end_min=120)
    await _activity(db, on_0, thread="m", timeline=[_span(0, 20)])
    await _activity(db, on_1, thread="m", timeline=[_span(60, 70)])
    await _activity(db, on_0, thread="s1", kind="subagent", timeline=[_span(5, 15)])
    await _activity(db, on_0, thread="s2", kind="subagent", timeline=[_span(20, 40)])
    await _activity(db, on_1, thread="s2", kind="subagent", timeline=[_span(65, 80)])
    await _activity(
        db, on_1, thread="s3", kind="subagent", timeline=[_span(70, 90)], level="names", agent_type="Explore"
    )
    await db.flush()
    return {"on_0": on_0, "on_1": on_1}


# ---------------------------------------------------------------------------
# Main row and subagent rows
# ---------------------------------------------------------------------------


async def test_a_main_thread_and_three_subagents_give_four_rows(db_session: AsyncSession, world: World) -> None:
    await _subagent_session(db_session, world)

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert set(rows) == {None, "s1", "s2", "s3"}
    assert main is not None and main.id == rows[None].id
    assert main.identity == "reporter" and main.thread_kind == "main"
    assert main.root_id == main.id and main.parent_id is None
    assert main.child_count == 3
    assert main.tool_slug == "claude-code" and main.projection_version == PROJECTION_VERSION
    assert main.started_at == T0 and main.last_activity_at == T0 + timedelta(minutes=120)
    assert main.tree_last_activity_at == main.last_activity_at
    for thread in ("s1", "s2", "s3"):
        child = rows[thread]
        assert child.thread_kind == "subagent" and child.identity == "reporter"
        assert child.parent_id == main.id and child.root_id == main.id and child.child_count == 0
    assert rows["s3"].agent_type == "Explore" and rows["s1"].agent_type is None
    assert rows["s2"].started_at == T0 + timedelta(minutes=20)
    assert rows["s2"].last_activity_at == T0 + timedelta(minutes=80)

    i0, i1 = world.issues[0].id, world.issues[1].id
    main_links = await _links(db_session, main)
    assert {k: _flags(v) for k, v in main_links.items()} == {
        i0: ("worked", False, True, False),
        i1: ("worked", False, True, False),
    }
    assert set(await _links(db_session, rows["s1"])) == {i0}
    assert set(await _links(db_session, rows["s2"])) == {i0, i1}
    assert set(await _links(db_session, rows["s3"])) == {i1}
    s2_links = await _links(db_session, rows["s2"])
    assert s2_links[i0].first_at == T0 + timedelta(minutes=20)
    assert s2_links[i0].last_at == T0 + timedelta(minutes=40)
    assert all(link.root_id == main.id and link.project_id == world.project.id for link in s2_links.values())


async def test_rebuilding_unchanged_sources_writes_nothing(db_session: AsyncSession, world: World) -> None:
    await _subagent_session(db_session, world)
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    before = {thread: row.updated_at for thread, row in (await _rows(db_session, world.agent)).items()}

    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert _writes(statements) == []
    after = {thread: row.updated_at for thread, row in (await _rows(db_session, world.agent)).items()}
    assert after == before


async def test_a_changed_issue_split_moves_links_and_drops_emptied_threads(
    db_session: AsyncSession, world: World
) -> None:
    entries = await _subagent_session(db_session, world)
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    first = await _rows(db_session, world.agent)

    # The reporter re-split: s3's record is gone, s1 now worked on issue 2.
    await db_session.execute(
        AgentWorkActivity.__table__.delete().where(AgentWorkActivity.thread == "s3")  # type: ignore[attr-defined]
    )
    on_2 = await _entry(db_session, world, world.issues[2], model="lab-model-2", start_min=10, end_min=30)
    s1 = (await db_session.execute(select(AgentWorkActivity).where(AgentWorkActivity.thread == "s1"))).scalar_one()
    s1.usage_entry_id = on_2.id
    await db_session.flush()
    del entries

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert set(rows) == {None, "s1", "s2"}
    assert rows[None].id == first[None].id and rows["s1"].id == first["s1"].id
    assert set(await _links(db_session, rows["s1"])) == {world.issues[2].id}
    assert rows[None].child_count == 2


async def test_a_thread_whose_every_record_is_cleared_is_dropped(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, entry, thread="m")
    record = await _activity(db_session, entry, thread="s1", kind="subagent")
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert set(await _rows(db_session, world.agent)) == {None, "s1"}

    record.timeline = []
    record.categories = {"edit": {"count": 0, "seconds": 0}}
    record.files_changed = 0
    await db_session.flush()
    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert set(rows) == {None}
    assert rows[None].child_count == 0


async def test_two_models_and_two_days_make_one_session(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[0], model="lab-model-1")
    await _entry(db_session, world, world.issues[0], model="lab-model-2")
    await _entry(db_session, world, world.issues[1], day=DAY + timedelta(days=1), start_min=1440, end_min=1500)

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert main is not None
    assert set(await _rows(db_session, world.agent)) == {None}
    assert main.last_activity_at == T0 + timedelta(minutes=1500)
    links = await _links(db_session, main)
    assert {k: _flags(v) for k, v in links.items()} == {
        world.issues[0].id: ("worked", True, False, False),
        world.issues[1].id: ("worked", True, False, False),
    }


async def test_a_usage_only_session_gives_one_row_with_usage_links(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[0])
    await _entry(db_session, world, None, project=world.project, model="lab-model-2")
    await _entry(db_session, world, None, model="lab-model-3")  # unassigned: no project, no link

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert main is not None and main.identity == "reporter" and main.child_count == 0
    assert set(await _rows(db_session, world.agent)) == {None}
    links = await _links(db_session, main)
    assert {k: _flags(v) for k, v in links.items()} == {
        world.issues[0].id: ("worked", True, False, False),
        None: ("worked", True, False, False),
    }
    assert main.client_name is None  # no window: the reporter's own client name is not the agent's


async def test_usage_an_activity_covers_does_not_link_the_main_row_again(
    db_session: AsyncSession, world: World
) -> None:
    entry = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, entry, thread="s1", kind="subagent")

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert main is not None
    assert await _links(db_session, main) == {}
    rows = await _rows(db_session, world.agent)
    assert {k: _flags(v) for k, v in (await _links(db_session, rows["s1"])).items()} == {
        world.issues[0].id: ("worked", False, True, False)
    }


async def test_a_moved_anchor_entry_moves_the_threads_link(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, entry, thread="s1", kind="subagent")
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    await db_session.commit()

    await AiUsageService().update(db_session, world.admin, entry, {"issue_id": world.issues[1].id})

    assert (world.agent.id, SESSION) in pending_rebuilds(db_session)
    await _svc.rebuild(db_session, world.agent.id, SESSION)  # what the queued task does
    rows = await _rows(db_session, world.agent)
    assert set(await _links(db_session, rows["s1"])) == {world.issues[1].id}


async def test_excluding_and_deleting_an_entry_queue_its_session(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, world.issues[0])
    await db_session.commit()
    usage = AiUsageService()

    await usage.set_excluded(db_session, world.admin, entry, True)
    assert pending_rebuilds(db_session) == [(world.agent.id, SESSION)]
    await db_session.commit()
    await usage.delete(db_session, world.admin, entry)
    assert pending_rebuilds(db_session) == [(world.agent.id, SESSION)]


async def test_an_excluded_entry_still_links_the_session(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, world.issues[0])
    entry.excluded_at = T0
    await db_session.flush()

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert main is not None and set(await _links(db_session, main)) == {world.issues[0].id}


async def test_a_session_whose_sources_are_gone_loses_its_rows(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, entry, thread="s1", kind="subagent")
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    child = await _entry(db_session, world, world.issues[1], session_id="awb-child", parent=SESSION)
    await _svc.rebuild(db_session, world.agent.id, "awb-child")

    await db_session.delete(entry)  # its activity cascades
    await db_session.flush()
    assert await _svc.rebuild(db_session, world.agent.id, SESSION) is None

    assert await _rows(db_session, world.agent) == {}
    # The child client session stays, now a root of its own.
    [orphan] = (await _rows(db_session, world.agent, "awb-child")).values()
    assert orphan.parent_id is None and orphan.root_id == orphan.id
    assert orphan.parent_external_session_id == SESSION
    del child


# ---------------------------------------------------------------------------
# Parents, children and the account
# ---------------------------------------------------------------------------


async def test_a_child_session_hangs_under_its_parent_in_either_order(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[1], session_id="awb-child", parent=SESSION)
    child = await _svc.rebuild(db_session, world.agent.id, "awb-child")
    assert child is not None and child.parent_id is None and child.root_id == child.id
    assert child.parent_external_session_id == SESSION

    entry = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, entry, thread="s1", kind="subagent")
    parent = await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert parent is not None
    child_row = (await _rows(db_session, world.agent, "awb-child"))[None]
    assert child_row.parent_id == parent.id and child_row.root_id == parent.id
    assert set((await _links(db_session, child_row)).values()) and all(
        link.root_id == parent.id for link in (await _links(db_session, child_row)).values()
    )
    parent_row = (await _rows(db_session, world.agent))[None]
    assert parent_row.child_count == 2  # its subagent and the child session
    assert child_row.child_count == 0

    # Built again from the other side: nothing moves.
    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, "awb-child")
    assert _writes(statements) == []


async def test_a_cycle_of_parents_keeps_one_root(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[0], session_id="awb-a", parent="awb-b")
    await _entry(db_session, world, world.issues[1], session_id="awb-b", parent="awb-a")

    await _svc.rebuild(db_session, world.agent.id, "awb-a")
    await _svc.rebuild(db_session, world.agent.id, "awb-b")
    await _svc.rebuild(db_session, world.agent.id, "awb-a")

    a = (await _rows(db_session, world.agent, "awb-a"))[None]
    b = (await _rows(db_session, world.agent, "awb-b"))[None]
    roots = {a.root_id, b.root_id}
    assert len(roots) == 1 and roots <= {a.id, b.id}
    root = a if a.root_id == a.id else b
    assert root.parent_id is None and root.child_count == 1


async def test_another_accounts_data_is_never_read(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[0])
    theirs = await _entry(db_session, world, world.issues[1], user=world.other)
    await _activity(db_session, theirs, thread="x1", kind="subagent")
    # Another account's session naming ours as its parent.
    await _entry(db_session, world, world.issues[2], user=world.other, session_id="awb-theirs", parent=SESSION)
    await _svc.rebuild(db_session, world.other.id, "awb-theirs")

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert main is not None and main.child_count == 0
    assert set(await _rows(db_session, world.agent)) == {None}
    assert set(await _links(db_session, main)) == {world.issues[0].id}
    [their_child] = (await _rows(db_session, world.other, "awb-theirs")).values()
    assert their_child.parent_id is None and their_child.root_id == their_child.id


# ---------------------------------------------------------------------------
# Declared windows
# ---------------------------------------------------------------------------


async def _mcp_window(db: AsyncSession, w: World, connection: str = "awb-conn-1") -> AgentSession:
    return await _sessions.get_or_create_session(
        db,
        w.key.id,
        w.agent.id,
        client=ClientInfo("claude-code", "2.1.0"),
        connection=connection,
        client_type=CLIENT_TYPE_MCP,
    )


async def test_a_declaring_window_turns_its_row_into_the_main_row(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    [origin] = (
        await db_session.execute(select(AgentWorkSession).where(AgentWorkSession.origin_session_id == window.id))
    ).scalars()
    origin_id = origin.id

    await _sessions.set_external(db_session, window.id, world.agent, SESSION, None)

    rows = await _rows(db_session, world.agent)
    assert set(rows) == {None}
    main = rows[None]
    assert main.id == origin_id and main.identity == "declared"
    assert (main.client_name, main.client_version) == ("claude-code", "2.1.0")
    connections = (
        await db_session.execute(
            select(AgentWorkSessionConnection.agent_session_id, AgentWorkSessionConnection.match).where(
                AgentWorkSessionConnection.work_session_id == main.id
            )
        )
    ).all()
    assert connections == [(window.id, "declared")]

    # Reporter data later: the same row, now known from the reporter.
    entry = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, entry, thread="s1", kind="subagent")
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    rows = await _rows(db_session, world.agent)
    assert rows[None].id == origin_id and rows[None].identity == "reporter"
    assert set(rows) == {None, "s1"}


async def test_a_declaring_windows_leftover_row_is_folded_by_the_rebuild(
    db_session: AsyncSession, world: World
) -> None:
    await _entry(db_session, world, world.issues[0])
    main = await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert main is not None
    window = await _mcp_window(db_session, world)
    # As if ``window_declared`` had failed: the window declares the id, its own row is still there.
    window.external_session_id = SESSION
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    left = (
        (await db_session.execute(select(AgentWorkSession).where(AgentWorkSession.origin_session_id == window.id)))
        .scalars()
        .all()
    )
    assert left == []
    connections = (
        await db_session.execute(
            select(AgentWorkSessionConnection.agent_session_id, AgentWorkSessionConnection.match).where(
                AgentWorkSessionConnection.work_session_id == main.id
            )
        )
    ).all()
    assert connections == [(window.id, "declared")]


async def test_marks_of_a_declaring_window_link_the_main_row(db_session: AsyncSession, world: World) -> None:
    window = await _mcp_window(db_session, world)
    await _sessions.set_external(db_session, window.id, world.agent, SESSION, None)
    await _svc.record_mark(db_session, window.id, world.issues[2], at=T0 + timedelta(minutes=3))
    await _entry(db_session, world, world.issues[0])

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    assert main is not None
    links = await _links(db_session, main)
    assert {k: _flags(v) for k, v in links.items()} == {
        world.issues[0].id: ("worked", True, False, False),
        world.issues[2].id: ("worked", False, False, True),
    }
    # The live mark and the rebuild agree: another rebuild writes nothing.
    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert _writes(statements) == []


async def test_a_webhook_session_with_a_declared_parent_hangs_under_it(db_session: AsyncSession, world: World) -> None:
    parent = await _sessions.open_webhook_session(db_session, world.agent, "awb-hermes-root", receiver_id=None)
    child = await _sessions.open_webhook_session(
        db_session, world.agent, "awb-hermes-child", receiver_id=None, parent_external_id="awb-hermes-root"
    )
    grandchild_first = await _sessions.open_webhook_session(
        db_session, world.agent, "awb-hermes-late", receiver_id=None, parent_external_id="awb-hermes-child"
    )
    del parent, child, grandchild_first

    root = (await _rows(db_session, world.agent, "awb-hermes-root"))[None]
    middle = (await _rows(db_session, world.agent, "awb-hermes-child"))[None]
    late = (await _rows(db_session, world.agent, "awb-hermes-late"))[None]
    assert root.identity == middle.identity == "declared"
    assert middle.parent_id == root.id and middle.root_id == root.id
    assert late.parent_id == middle.id and late.root_id == root.id
    assert root.child_count == 2


async def test_a_webhook_child_declared_before_its_parent_is_hung_under_it_later(
    db_session: AsyncSession, world: World
) -> None:
    await _sessions.open_webhook_session(
        db_session, world.agent, "awb-hermes-kid", receiver_id=None, parent_external_id="awb-hermes-mom"
    )
    kid = (await _rows(db_session, world.agent, "awb-hermes-kid"))[None]
    assert kid.parent_id is None and kid.root_id == kid.id

    await _sessions.open_webhook_session(db_session, world.agent, "awb-hermes-mom", receiver_id=None)

    mom = (await _rows(db_session, world.agent, "awb-hermes-mom"))[None]
    kid = (await _rows(db_session, world.agent, "awb-hermes-kid"))[None]
    assert kid.parent_id == mom.id and kid.root_id == mom.id and mom.child_count == 1


async def test_a_rest_call_naming_a_client_session_builds_its_row(db_session: AsyncSession, world: World) -> None:
    window = await _sessions.get_or_create_session(
        db_session, world.key.id, world.agent.id, user_agent="hermes-agent/1.0", external_id="awb-rest-session"
    )

    [main] = (await _rows(db_session, world.agent, "awb-rest-session")).values()
    assert main.identity == "declared"
    connections = (
        (
            await db_session.execute(
                select(AgentWorkSessionConnection.agent_session_id).where(
                    AgentWorkSessionConnection.work_session_id == main.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert connections == [window.id]


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("threads", [1, 40])
async def test_a_rebuild_reads_at_most_nine_times(db_session: AsyncSession, world: World, threads: int) -> None:
    window = await _mcp_window(db_session, world)
    await _sessions.set_external(db_session, window.id, world.agent, SESSION, None)
    await _svc.record_mark(db_session, window.id, world.issues[2])
    entries = [await _entry(db_session, world, world.issues[n % 2], day=DAY + timedelta(days=n % 3)) for n in range(4)]
    for n in range(threads):
        await _activity(db_session, entries[n % 4], thread=f"t{n}", kind="subagent")

    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert len(_reads(statements)) <= 9, _reads(statements)
    assert len(await _rows(db_session, world.agent)) == threads + 1

    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert len(_reads(statements)) <= 9
    assert _writes(statements) == []


async def test_rebuilds_work_under_a_generic_plan(db_session: AsyncSession, world: World) -> None:
    """The inserts' conflict targets match the indexes under a cached generic plan (no bound constants)."""
    await db_session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    for n in range(7):
        session_id = f"awb-generic-{n}"
        entry = await _entry(db_session, world, world.issues[n % 3], session_id=session_id)
        await _activity(db_session, entry, thread=f"g{n}", kind="subagent")
        # The reporter's data first (the main row is inserted), then a window declares the id and marks.
        await _svc.rebuild(db_session, world.agent.id, session_id)
        window = await _mcp_window(db_session, world, connection=f"awb-generic-conn-{n}")
        await _sessions.set_external(db_session, window.id, world.agent, session_id, None)
        await _svc.record_mark(db_session, window.id, world.issues[n % 3])
        await _svc.rebuild(db_session, world.agent.id, session_id)
        rows = await _rows(db_session, world.agent, session_id)
        assert set(rows) == {None, f"g{n}"}
        links = await _links(db_session, rows[None])
        assert {k: _flags(v) for k, v in links.items()} == {world.issues[n % 3].id: ("worked", False, False, True)}


# ---------------------------------------------------------------------------
# Hand-off after commit
# ---------------------------------------------------------------------------


async def test_a_failed_enqueue_is_logged_and_never_raises(
    db_session: AsyncSession, _no_agent_session_rebuild_queue: Any
) -> None:
    from specivo.services import agent_work_session_rebuilds as rebuilds

    _no_agent_session_rebuild_queue.side_effect = ConnectionError("broker down")
    assert rebuilds.hand_off([(9_999_001, "awb-dead-broker")]) == 0
    # The dedup key was dropped again, so the next commit queues it.
    _no_agent_session_rebuild_queue.side_effect = None
    assert rebuilds.hand_off([(9_999_001, "awb-dead-broker")]) == 1


async def test_without_redis_every_rebuild_is_queued(
    monkeypatch: pytest.MonkeyPatch, _no_agent_session_rebuild_queue: Any
) -> None:
    from specivo.services import agent_work_session_rebuilds as rebuilds

    def broken() -> Any:
        raise ConnectionError("redis down")

    monkeypatch.setattr(rebuilds, "_sync_redis", broken)
    assert rebuilds.hand_off([(9_999_002, "a"), (9_999_002, "b"), (9_999_003, "a")]) == 2
    calls = sorted(call.kwargs["args"] for call in _no_agent_session_rebuild_queue.call_args_list)
    assert calls == [[9_999_002, ["a", "b"]], [9_999_003, ["a"]]]


async def test_a_rolled_back_write_queues_nothing(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, world.issues[0])
    await db_session.commit()
    savepoint = await db_session.begin_nested()
    await AiUsageService().set_excluded(db_session, world.admin, entry, True)
    assert pending_rebuilds(db_session) == [(world.agent.id, SESSION)]
    await savepoint.rollback()
    assert pending_rebuilds(db_session) == []


# ---------------------------------------------------------------------------
# Periodic refresh
# ---------------------------------------------------------------------------


async def test_the_refresh_catches_up_with_the_windows_activity(db_session: AsyncSession, world: World) -> None:
    from specivo.core.utils import utcnow
    from specivo.tasks.agent_sessions import refresh_active

    lone = await _mcp_window(db_session, world, connection="awb-refresh-lone")
    declaring = await _mcp_window(db_session, world, connection="awb-refresh-declared")
    await _sessions.set_external(db_session, declaring.id, world.agent, SESSION, None)
    later = utcnow() + timedelta(seconds=30)
    lone.last_activity_at = declaring.last_activity_at = later
    lone.client_name, lone.client_version = "codex", "0.9.0"
    await db_session.commit()

    assert await refresh_active(db_session) >= 2

    [lone_row] = (
        await db_session.execute(
            select(AgentWorkSession)
            .where(AgentWorkSession.origin_session_id == lone.id)
            .execution_options(populate_existing=True)
        )
    ).scalars()
    assert lone_row.last_activity_at == lone_row.tree_last_activity_at == later
    assert lone_row.client_name == "codex"
    main = (await _rows(db_session, world.agent))[None]
    assert main.last_activity_at == main.tree_last_activity_at == later


async def test_a_parent_below_the_row_is_refused_also_deep_in_a_tree(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[0], session_id="awb-g")
    await _entry(db_session, world, world.issues[0], session_id="awb-m", parent="awb-g", start_min=0, end_min=10)
    await _entry(db_session, world, world.issues[1], session_id="awb-p", parent="awb-m")
    for session_id in ("awb-g", "awb-m", "awb-p"):
        await _svc.rebuild(db_session, world.agent.id, session_id)
    g = (await _rows(db_session, world.agent, "awb-g"))[None]
    assert g.child_count == 2

    # M's newest entry now names its own child P as its parent.
    await _entry(db_session, world, world.issues[2], session_id="awb-m", parent="awb-p", start_min=20, end_min=30)
    await _svc.rebuild(db_session, world.agent.id, "awb-m")

    m = (await _rows(db_session, world.agent, "awb-m"))[None]
    p = (await _rows(db_session, world.agent, "awb-p"))[None]
    g = (await _rows(db_session, world.agent, "awb-g"))[None]
    # The cycle is kept apart: M becomes a root with P under it, and the tree stays consistent.
    assert m.parent_id is None and m.root_id == m.id and p.parent_id == m.id and p.root_id == m.id
    assert m.child_count == 1 and g.child_count == 0


async def test_a_resend_naming_another_session_queues_both(db_session: AsyncSession, world: World) -> None:
    from specivo.services.ai_usage_service import AiUsageInput

    usage = AiUsageService()
    data = AiUsageInput(
        tool="claude-code",
        model="lab-model-1",
        usage_date=DAY,
        provider="testlab",
        tokens={"input": 10, "output": 1},
        external_session_id="awb-first",
        idempotency_key="awb-resend-key",
        project_id=world.project.id,
    )
    await usage.upsert(db_session, world.agent, data, source="reporter")
    await db_session.commit()
    data.external_session_id = "awb-second"
    await usage.upsert(db_session, world.agent, data, source="reporter")
    assert set(pending_rebuilds(db_session)) == {(world.agent.id, "awb-first"), (world.agent.id, "awb-second")}


# ---------------------------------------------------------------------------
# Specivo steps of a shared connection, assigned to threads
# ---------------------------------------------------------------------------


def _step(
    db: AsyncSession, w: World, window: AgentSession, seconds: float, tool: str, issue: Issue | None = None
) -> None:
    """One audit row of *window* at ``T0 + seconds`` naming *issue* (in the project) or nothing."""
    from specivo.services.security_audit_service import bounded_log

    details: dict[str, Any] = {"tool": tool, "source": "mcp"}
    if issue is not None:
        details["issue_ref"] = f"{issue.project_key}-{issue.sequence_number}"
    db.add(
        bounded_log(
            {
                "event_type": "resource_access",
                "user_id": w.agent.id,
                "project_id": w.project.id if issue is not None else None,
                "agent_session_id": window.id,
                "details": details,
                "created_at": T0 + timedelta(seconds=seconds),
            }
        )
    )


def _sec(start: float, end: float, category: str = "mcp") -> list[str]:
    return [_iso(T0 + timedelta(seconds=start)), _iso(T0 + timedelta(seconds=end)), category]


async def _parallel_session(db: AsyncSession, w: World, *, same_issue: bool = False) -> AgentSession:
    """A declared window; the main thread waits (100-400 s) while s1 (on issue 0) and s2 (on issue 1, or 0)
    run in parallel (s1 120-300 s, s2 150-350 s)."""
    window = await _mcp_window(db, w)
    await _sessions.set_external(db, window.id, w.agent, SESSION, None)
    on_0 = await _entry(db, w, w.issues[0])
    on_1 = on_0 if same_issue else await _entry(db, w, w.issues[1])
    await _activity(db, on_0, thread="m", timeline=[_sec(0, 100, "edit"), _sec(100, 400, "subagent")])
    await _activity(db, on_0, thread="s1", kind="subagent", timeline=[_sec(120, 300)])
    await _activity(db, on_1, thread="s2", kind="subagent", timeline=[_sec(150, 350)])
    return window


async def test_parallel_subagents_on_different_issues_get_their_own_steps(
    db_session: AsyncSession, world: World
) -> None:
    window = await _parallel_session(db_session, world)
    i0, i1 = world.issues[0], world.issues[1]
    _step(db_session, world, window, 200, "update_issue", i0)
    _step(db_session, world, window, 210, "add_comment", i0)
    _step(db_session, world, window, 220, "update_issue", i1)
    _step(db_session, world, window, 230, "add_comment", i1)
    _step(db_session, world, window, 240, "whoami")  # during the overlap: no issue, on the parent
    _step(db_session, world, window, 50, "list_issues")  # the main thread's own work
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert {t: r.step_count for t, r in rows.items()} == {None: 2, "s1": 2, "s2": 2}
    assert {r.steps_basis for r in rows.values()} == {"thread_time"}
    s1_links, s2_links = await _links(db_session, rows["s1"]), await _links(db_session, rows["s2"])
    assert s1_links[i0.id].step_count == 2 and s2_links[i1.id].step_count == 2
    assert set(s1_links) == {i0.id} and set(s2_links) == {i1.id}
    # Steps naming no issue count on no link: the main row keeps only its worked links.
    main_links = await _links(db_session, rows[None])
    assert all(link.step_count == 0 for link in main_links.values())
    assert None not in main_links


async def test_parallel_subagents_on_the_same_issue_leave_their_steps_on_the_parent(
    db_session: AsyncSession, world: World
) -> None:
    window = await _parallel_session(db_session, world, same_issue=True)
    _step(db_session, world, window, 200, "update_issue", world.issues[0])
    _step(db_session, world, window, 330, "update_issue", world.issues[0])  # only s2 then
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert {t: r.step_count for t, r in rows.items()} == {None: 1, "s1": 0, "s2": 1}
    main_links = await _links(db_session, rows[None])
    assert main_links[world.issues[0].id].step_count == 1


async def test_a_call_while_the_main_thread_waits_is_the_foreground_subagents(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)
    await _sessions.set_external(db_session, window.id, world.agent, SESSION, None)
    entry = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, entry, thread="m", timeline=[_sec(0, 100, "edit"), _sec(100, 400, "subagent")])
    await _activity(db_session, entry, thread="s1", kind="subagent", timeline=[_sec(150, 160)])
    _step(db_session, world, window, 162, "add_comment", world.issues[0])  # 2 s after the segment: in the slack
    _step(db_session, world, window, 250, "add_comment", world.issues[0])  # nobody covers it: unassigned
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert rows["s1"].step_count == 1 and rows[None].step_count == 1


async def test_a_session_without_activity_rows_counts_every_step_on_the_parent(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)
    await _sessions.set_external(db_session, window.id, world.agent, SESSION, None)
    await _entry(db_session, world, world.issues[0])
    _step(db_session, world, window, 10, "update_issue", world.issues[0])
    _step(db_session, world, window, 20, "whoami")
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert set(rows) == {None}
    assert (rows[None].step_count, rows[None].steps_basis) == (2, "connection")
    assert (await _links(db_session, rows[None]))[world.issues[0].id].step_count == 1


async def test_a_session_without_a_connection_counts_no_steps(db_session: AsyncSession, world: World) -> None:
    await _subagent_session(db_session, world)

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    # Specivo saw no step of it, and cannot say it made none: shown as "–", not 0.
    assert {r.steps_basis for r in rows.values()} == {"none"} and {r.step_count for r in rows.values()} == {0}


async def test_a_step_on_an_issue_no_thread_worked_on_adds_a_touched_link(
    db_session: AsyncSession, world: World
) -> None:
    window = await _parallel_session(db_session, world)
    _step(db_session, world, window, 130, "show_issue", world.issues[2])  # only s1 runs at 130 s
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    link = (await _links(db_session, rows["s1"]))[world.issues[2].id]
    assert _flags(link) == ("touched", False, False, False) and link.step_count == 1
    assert link.first_at == link.last_at == T0 + timedelta(seconds=130)

    # The step goes away: so does the link.
    from specivo.models.security_audit import SecurityAuditLog

    await db_session.execute(SecurityAuditLog.__table__.delete().where(SecurityAuditLog.agent_session_id == window.id))
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert world.issues[2].id not in await _links(db_session, rows["s1"])


async def test_step_counts_are_idempotent(db_session: AsyncSession, world: World) -> None:
    window = await _parallel_session(db_session, world)
    for n in range(5):
        _step(db_session, world, window, 200 + n, "update_issue", world.issues[n % 2])
    _step(db_session, world, window, 140, "show_issue", world.issues[2])
    await db_session.flush()
    await _svc.rebuild(db_session, world.agent.id, SESSION)

    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert _writes(statements) == []


async def test_only_the_newest_steps_are_read(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import agent_session_steps

    monkeypatch.setattr(agent_session_steps, "STEP_READ_LIMIT", 3)
    window = await _parallel_session(db_session, world)
    for n in range(5):
        _step(db_session, world, window, 200 + n, "update_issue", world.issues[0])
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert rows["s1"].step_count == 3 and rows["s1"].steps_truncated and rows[None].steps_truncated
    assert (await _links(db_session, rows["s1"]))[world.issues[0].id].step_count == 3


async def test_an_unmatched_window_counts_its_steps_on_its_connection_only_row(
    db_session: AsyncSession, world: World
) -> None:
    window = await _mcp_window(db_session, world)
    await _svc.record_mark(db_session, window.id, world.issues[0], at=T0)
    _step(db_session, world, window, 10, "update_issue", world.issues[0])
    _step(db_session, world, window, 20, "show_issue", world.issues[1])
    _step(db_session, world, window, 30, "whoami")
    await db_session.flush()

    row = await _svc.rebuild_window(db_session, window.id)

    assert row is not None and (row.step_count, row.steps_basis) == (3, "connection")
    links = await _links(db_session, row)
    assert _flags(links[world.issues[0].id]) == ("worked", False, False, True)
    assert links[world.issues[0].id].step_count == 1
    assert _flags(links[world.issues[1].id]) == ("touched", False, False, False)
    assert links[world.issues[1].id].step_count == 1

    with _statements(db_session) as statements:
        await _svc.rebuild_window(db_session, window.id)
    assert _writes(statements) == []


# ---------------------------------------------------------------------------
# Nesting by parent thread (optional record field parent_thread)
# ---------------------------------------------------------------------------


async def _threads(db: AsyncSession, w: World, parents: dict[str, str | None]) -> AiUsageEntry:
    """One entry, a main thread and one subagent per key of *parents* naming its parent thread."""
    entry = await _entry(db, w, w.issues[0])
    await _activity(db, entry, thread="m", timeline=[_span(0, 5)])
    for n, (thread, parent) in enumerate(parents.items()):
        row = await _activity(db, entry, thread=thread, kind="subagent", timeline=[_span(6 + n, 7 + n)])
        row.parent_thread = parent
    await db.flush()
    return entry


async def test_a_subagent_started_by_a_subagent_hangs_under_it(db_session: AsyncSession, world: World) -> None:
    await _threads(db_session, world, {"s1": None, "s2": "s1", "s3": "s2", "s4": "s1"})

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert main is not None
    assert rows["s1"].parent_id == main.id
    assert rows["s2"].parent_id == rows["s1"].id and rows["s4"].parent_id == rows["s1"].id
    assert rows["s3"].parent_id == rows["s2"].id
    for thread in ("s1", "s2", "s3", "s4"):
        assert rows[thread].root_id == main.id and rows[thread].main_id == main.id, thread
    assert main.child_count == 4 and main.main_id is None


async def test_an_unknown_or_own_parent_thread_falls_back_to_the_main_row(
    db_session: AsyncSession, world: World
) -> None:
    await _threads(db_session, world, {"s1": "nobody", "s2": "m"})

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert main is not None
    # "m" is the main thread's hash: not a subagent of the session, so the main row.
    assert rows["s1"].parent_id == main.id and rows["s2"].parent_id == main.id


async def test_a_cycle_of_parent_threads_falls_back_to_the_main_row(db_session: AsyncSession, world: World) -> None:
    await _threads(db_session, world, {"a": "b", "b": "c", "c": "a", "d": "c"})

    main = await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert main is not None
    assert {rows[t].parent_id for t in ("a", "b", "c")} == {main.id}
    # Below the loop, the row keeps its parent, which now hangs under the main row.
    assert rows["d"].parent_id == rows["c"].id


async def test_a_changed_parent_thread_moves_the_row_and_an_unchanged_one_writes_nothing(
    db_session: AsyncSession, world: World
) -> None:
    await _threads(db_session, world, {"s1": None, "s2": None, "s3": "s1"})
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    rows = await _rows(db_session, world.agent)
    with _statements(db_session) as seen:
        await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert _writes(seen) == []

    record = (await db_session.execute(select(AgentWorkActivity).where(AgentWorkActivity.thread == "s3"))).scalar_one()
    record.parent_thread = "s2"
    await db_session.flush()
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    moved = await _rows(db_session, world.agent)
    assert moved["s3"].id == rows["s3"].id and moved["s3"].parent_id == rows["s2"].id
    # A record leaving it out again puts the row back under the main row.
    record.parent_thread = None
    await db_session.flush()
    await _svc.rebuild(db_session, world.agent.id, SESSION)
    assert (await _rows(db_session, world.agent))["s3"].parent_id == rows[None].id


async def test_the_newest_record_naming_a_parent_thread_wins(db_session: AsyncSession, world: World) -> None:
    older = await _entry(db_session, world, world.issues[0], day=DAY - timedelta(days=1))
    newer = await _entry(db_session, world, world.issues[0])
    for entry in (older, newer):
        await _activity(db_session, entry, thread="p1", kind="subagent", timeline=[_span(1, 2)])
        await _activity(db_session, entry, thread="p2", kind="subagent", timeline=[_span(3, 4)])
    old_row = await _activity(db_session, older, thread="c1", kind="subagent", timeline=[_span(5, 6)])
    new_row = await _activity(db_session, newer, thread="c1", kind="subagent", timeline=[_span(5, 6)])
    old_row.parent_thread, new_row.parent_thread = "p1", "p2"
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert rows["c1"].parent_id == rows["p2"].id


async def test_a_newer_record_leaving_the_parent_thread_out_puts_the_row_under_the_main_row(
    db_session: AsyncSession, world: World
) -> None:
    older = await _entry(db_session, world, world.issues[0], day=DAY - timedelta(days=1))
    newer = await _entry(db_session, world, world.issues[0])
    await _activity(db_session, older, thread="p1", kind="subagent", timeline=[_span(1, 2)])
    old_row = await _activity(db_session, older, thread="c1", kind="subagent", timeline=[_span(5, 6)])
    await _activity(db_session, newer, thread="c1", kind="subagent", timeline=[_span(5, 6)])
    old_row.parent_thread = "p1"
    await db_session.flush()

    await _svc.rebuild(db_session, world.agent.id, SESSION)

    rows = await _rows(db_session, world.agent)
    assert rows["c1"].parent_id == rows[None].id
