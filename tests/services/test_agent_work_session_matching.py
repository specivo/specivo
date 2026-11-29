"""Agent sessions read model: tying a connection without a client session id to its client session by marks.

A window's mark ``(issue K, time t)`` matches a client session of the same
account that worked on K around t: an ``agent_log`` usage entry on K whose
span, widened by 120 seconds, contains t, or an activity row anchored on K
with a timeline segment within 120 seconds of t. A mark two client sessions
explain at once matches neither; a window whose marks match different
sessions at different times is linked to each. A mark that sessions of one
session tree explain at once (a parent and its child, two siblings) matches
their lowest common ancestor; sessions of two trees still block. A matched window's
"connection only" row becomes the session's main row when it has none, else
it goes; a window that loses its match gets its row back.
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
from sqlalchemy import event, select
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
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.agent_session_service import CLIENT_TYPE_MCP, AgentSessionService, ClientInfo
from specivo.services.agent_work_session_builder import (
    MARK_MATCH_SLACK_SECONDS,
    MarkEvidence,
    MarkSource,
    SessionTree,
    marks_for,
    match_windows,
)
from specivo.services.agent_work_session_rebuilds import pending_rebuilds
from specivo.services.agent_work_session_service import AgentWorkSessionService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = AgentWorkSessionService()
_sessions = AgentSessionService()
DAY = date(2026, 11, 26)
T0 = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
S1 = "awm-session-1"
S2 = "awm-session-2"
PARENT = "awm-parent"
CHILD = "awm-child"
SIBLING = "awm-sibling"
SLACK = timedelta(seconds=MARK_MATCH_SLACK_SECONDS)


@dataclass
class World:
    agent: User
    other: User
    key: ApiKey
    other_key: ApiKey
    project: Project
    issues: list[Issue]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> AsyncIterator[World]:
    status = StatusFactory.build(name="Awm Open")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Awm Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Awm Normal")
    project = ProjectFactory.build(key="AWMVIS", identifier="awmvis", is_public=False)
    agent = ServiceAccountFactory.build(login="awm_agent", status="active")
    other = ServiceAccountFactory.build(login="awm_other", status="active")
    db_session.add_all([tracker, priority, project, agent, other])
    await db_session.flush()
    role = Role(
        name="Awm Reporter", permissions=["view_issues", "log_ai_usage"], builtin=0, issues_visibility="default"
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
            subject=f"Awm issue {n}",
        )
        for n in range(3)
    ]
    db_session.add_all(issues)
    await db_session.flush()
    key, _raw = await ApiKeyService().create_key(db_session, user_id=agent.id, name="awm-key")
    other_key, _raw = await ApiKeyService().create_key(db_session, user_id=other.id, name="awm-other-key")
    await db_session.commit()
    clear_role_cache(db_session)
    yield World(agent, other, key, other_key, project, issues)
    clear_role_cache(db_session)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def _entry(
    db: AsyncSession,
    w: World,
    issue: Issue | None,
    *,
    session_id: str = S1,
    user: User | None = None,
    start: float = 7,
    end: float = 600,
    method: str = "agent_log",
    tool: str = "claude-code",
    model: str = "lab-model-1",
    parent: str | None = None,
) -> AiUsageEntry:
    user = user or w.agent
    entry = AiUsageEntry(
        project_id=w.project.id,
        issue_id=issue.id if issue is not None else None,
        user_id=user.id,
        reporter_user_id=user.id,
        source="manual",
        attribution_method=method,
        tool_slug=tool,
        provider="testlab",
        model=model,
        usage_date=DAY,
        started_at=_at(start),
        ended_at=_at(end),
        request_count=1,
        input=1000,
        output=100,
        cost_type="api",
        priced_at=datetime(DAY.year, DAY.month, DAY.day, tzinfo=UTC),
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
    segments: list[tuple[float, float]],
    *,
    thread: str | None = None,
    kind: str = "main",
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
        level="counts",
        activity_version=1,
        categories={"edit": {"count": 1, "seconds": 60}},
        timeline=[[_iso(_at(a)), _iso(_at(b)), "edit"] for a, b in segments],
        details={},
        files_changed=1,
    )
    db.add(row)
    await db.flush()
    return row


async def _window(
    db: AsyncSession,
    w: World,
    connection: str = "awm-conn-1",
    *,
    client: str = "claude-code",
    user: User | None = None,
    key: ApiKey | None = None,
) -> AgentSession:
    window = await _sessions.get_or_create_session(
        db,
        (key or w.key).id,
        (user or w.agent).id,
        client=ClientInfo(client, "2.1.0"),
        connection=connection,
        client_type=CLIENT_TYPE_MCP,
    )
    # The window's time around the test's marks (it opened "now").
    window.started_at = _at(-300)
    window.last_activity_at = _at(3600)
    await db.flush()
    return window


async def _mark(db: AsyncSession, window: AgentSession, issue: Issue, seconds: float) -> None:
    await _svc.record_mark(db, window.id, issue, at=_at(seconds))


async def _origin(db: AsyncSession, window: AgentSession) -> AgentWorkSession | None:
    return (
        await db.execute(
            select(AgentWorkSession)
            .where(AgentWorkSession.origin_session_id == window.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _main(db: AsyncSession, user: User, session_id: str = S1) -> AgentWorkSession | None:
    return (
        await db.execute(
            select(AgentWorkSession)
            .where(
                AgentWorkSession.user_id == user.id,
                AgentWorkSession.external_session_id == session_id,
                AgentWorkSession.thread.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _connections(db: AsyncSession, window: AgentSession) -> set[tuple[str | None, str, int]]:
    rows = await db.execute(
        select(
            AgentWorkSession.external_session_id,
            AgentWorkSessionConnection.match,
            AgentWorkSessionConnection.evidence,
        )
        .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionConnection.work_session_id)
        .where(AgentWorkSessionConnection.agent_session_id == window.id)
        .execution_options(populate_existing=True)
    )
    return {tuple(row) for row in rows.all()}  # type: ignore[misc]


async def _links(db: AsyncSession, row: AgentWorkSession) -> dict[int | None, AgentWorkSessionIssue]:
    result = await db.execute(
        select(AgentWorkSessionIssue)
        .where(AgentWorkSessionIssue.work_session_id == row.id)
        .execution_options(populate_existing=True)
    )
    return {link.issue_id: link for link in result.scalars().all()}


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


def _reads(statements: list[str]) -> list[str]:
    def write(s: str) -> bool:
        text_ = s.lstrip().upper()
        return any(word in text_ for word in ("INSERT INTO ", "UPDATE ", "DELETE FROM "))

    return [
        s
        for s in statements
        if s.lstrip().upper().split()[0] in {"SELECT", "WITH"} and not write(s) and "pg_advisory_xact_lock" not in s
    ]


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


async def test_a_mark_near_an_agent_log_entry_links_the_window_and_its_row_becomes_the_main_row(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    origin = await _origin(db_session, window)
    assert origin is not None
    origin_id = origin.id
    await _entry(db_session, world, world.issues[0], start=7)

    main = await _svc.rebuild(db_session, world.agent.id, S1)

    assert main is not None
    # Window first: its "connection only" row became the main row in place, so its id stays valid.
    assert main.id == origin_id and main.identity == "reporter"
    assert await _origin(db_session, window) is None
    assert await _connections(db_session, window) == {(S1, "marks", 1)}
    links = await _links(db_session, main)
    assert links[world.issues[0].id].via_mark and links[world.issues[0].id].via_usage
    # Nothing changes on a second rebuild.
    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, S1)
    assert [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))] == []


async def test_reporter_data_first_then_the_window_its_row_is_deleted(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[0], start=7)
    main = await _svc.rebuild(db_session, world.agent.id, S1)
    assert main is not None
    main_id = main.id
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    assert await _origin(db_session, window) is not None

    main = await _svc.rebuild(db_session, world.agent.id, S1)

    assert main is not None and main.id == main_id
    assert await _origin(db_session, window) is None
    assert await _connections(db_session, window) == {(S1, "marks", 1)}


@pytest.mark.parametrize(
    ("start", "matched"),
    [(5 + MARK_MATCH_SLACK_SECONDS, True), (5 + MARK_MATCH_SLACK_SECONDS + 1, False)],
)
async def test_the_entry_slack_boundary(db_session: AsyncSession, world: World, start: int, matched: bool) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=start, end=start + 600)

    await _svc.rebuild(db_session, world.agent.id, S1)

    assert (await _connections(db_session, window) == {(S1, "marks", 1)}) is matched
    assert (await _origin(db_session, window) is None) is matched


@pytest.mark.parametrize(
    ("segment_end", "matched"),
    [(1000 - MARK_MATCH_SLACK_SECONDS, True), (1000 - MARK_MATCH_SLACK_SECONDS - 1, False)],
)
async def test_the_activity_slack_boundary(
    db_session: AsyncSession, world: World, segment_end: int, matched: bool
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 1000)
    # Not an agent_log entry: only its activity's timeline can match.
    entry = await _entry(db_session, world, world.issues[0], start=0, end=2000, method="explicit")
    await _activity(db_session, entry, [(600, segment_end), (1500, 1600)])

    await _svc.rebuild(db_session, world.agent.id, S1)

    assert (await _connections(db_session, window) == {(S1, "marks", 1)}) is matched


async def test_an_entry_not_attributed_from_the_agent_log_does_not_match(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=7, method="mcp_session")

    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_a_mark_on_another_issue_does_not_match(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[1], 5)
    await _entry(db_session, world, world.issues[0], start=7)

    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_two_sessions_on_the_same_issue_at_the_same_time_match_neither(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    # Another unique mark of S1: an ambiguous mark still blocks the match (a wrong match is worse than none).
    await _mark(db_session, window, world.issues[1], 900)
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7)
    await _entry(db_session, world, world.issues[1], session_id=S1, start=880, end=1200, model="lab-model-2")
    await _entry(db_session, world, world.issues[0], session_id=S2, start=0)

    await _svc.rebuild(db_session, world.agent.id, S1)
    await _svc.rebuild(db_session, world.agent.id, S2)

    assert await _connections(db_session, window) == {(None, "origin", 0)}
    origin = await _origin(db_session, window)
    assert origin is not None
    assert set(await _links(db_session, origin)) == {world.issues[0].id, world.issues[1].id}


async def test_one_connection_with_two_client_sessions_at_different_times(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[1], 1805)
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7, end=1700)
    await _entry(db_session, world, world.issues[1], session_id=S2, start=1807, end=3000)

    first = await _svc.rebuild(db_session, world.agent.id, S1)
    second = await _svc.rebuild(db_session, world.agent.id, S2)

    assert first is not None and second is not None
    assert await _connections(db_session, window) == {(S1, "marks", 1), (S2, "marks", 1)}
    assert await _origin(db_session, window) is None
    # Each session gets the marks that matched it, not the other's.
    first_links = await _links(db_session, first)
    second_links = await _links(db_session, second)
    assert first_links[world.issues[0].id].via_mark and world.issues[1].id not in first_links
    assert second_links[world.issues[1].id].via_mark and world.issues[0].id not in second_links


async def test_a_window_matched_one_issue_twice_at_two_times_to_two_sessions(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[0], 2005)  # the same mark row: first 5, last 2005
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7, end=1700)
    await _entry(db_session, world, world.issues[0], session_id=S2, start=2007, end=3000)

    first = await _svc.rebuild(db_session, world.agent.id, S1)
    second = await _svc.rebuild(db_session, world.agent.id, S2)

    assert first is not None and second is not None
    assert await _connections(db_session, window) == {(S1, "marks", 1), (S2, "marks", 1)}
    one = (await _links(db_session, first))[world.issues[0].id]
    two = (await _links(db_session, second))[world.issues[0].id]
    # Each link spans its own session's usage and the instant that matched it, never the other's.
    assert (one.first_at, one.last_at) == (_at(5), _at(1700))
    assert (two.first_at, two.last_at) == (_at(2005), _at(3000))


async def test_a_window_with_a_declared_id_is_never_matched_by_marks(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _sessions.set_external(db_session, window.id, world.agent, "awm-declared", None)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7)

    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _connections(db_session, window) == {("awm-declared", "declared", 0)}


async def test_a_window_of_another_ai_tool_is_not_matched(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world, client="codex-mcp-client")
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=7, tool="claude-code")

    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_windows_and_data_of_another_account_are_never_candidates(db_session: AsyncSession, world: World) -> None:
    theirs = await _window(db_session, world, "awm-conn-other", user=world.other, key=world.other_key)
    await _mark(db_session, theirs, world.issues[0], 5)
    mine = await _window(db_session, world)
    await _mark(db_session, mine, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=7)
    # The other account's session on the same issue at the same time makes nothing ambiguous here.
    await _entry(db_session, world, world.issues[0], session_id=S2, user=world.other, start=7)

    await _svc.rebuild(db_session, world.agent.id, S1)
    await _svc.rebuild(db_session, world.other.id, S2)

    assert await _connections(db_session, theirs) == {(S2, "marks", 1)}
    assert await _connections(db_session, mine) == {(S1, "marks", 1)}
    main = await _main(db_session, world.agent)
    assert main is not None and main.user_id == world.agent.id


async def test_a_resend_that_removes_the_matching_segment_gives_the_window_its_row_back(
    db_session: AsyncSession, world: World
) -> None:
    await _entry(db_session, world, world.issues[2], start=0, end=3000, method="explicit")
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    entry = await _entry(db_session, world, world.issues[0], start=7)
    await _svc.rebuild(db_session, world.agent.id, S1)
    assert await _connections(db_session, window) == {(S1, "marks", 1)}
    main = await _main(db_session, world.agent)
    assert main is not None and world.issues[0].id in await _links(db_session, main)

    # A re-send: the reporter no longer attributes that span from the agent's marks.
    entry.attribution_method = "repo"
    await db_session.flush()
    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _connections(db_session, window) == {(None, "origin", 0)}
    origin = await _origin(db_session, window)
    assert origin is not None
    assert {k: v.via_mark for k, v in (await _links(db_session, origin)).items()} == {world.issues[0].id: True}
    main = await _main(db_session, world.agent)
    assert main is not None
    # The usage link stays; the mark link left with the window (the live-mark margin does not hold an old mark).
    assert {k: v.via_mark for k, v in (await _links(db_session, main)).items()} == {
        world.issues[0].id: False,
        world.issues[2].id: False,
    }


async def test_a_session_whose_entries_are_gone_releases_its_windows(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    entry = await _entry(db_session, world, world.issues[0], start=7)
    await _svc.rebuild(db_session, world.agent.id, S1)
    assert await _origin(db_session, window) is None

    await db_session.delete(entry)
    await db_session.flush()
    assert await _svc.rebuild(db_session, world.agent.id, S1) is None

    assert await _main(db_session, world.agent) is None
    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_another_sessions_new_data_queues_the_session_it_unmatches(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7)
    await _svc.rebuild(db_session, world.agent.id, S1)
    assert await _connections(db_session, window) == {(S1, "marks", 1)}

    # S2 turns out to have worked on the same issue at the same time.
    await _entry(db_session, world, world.issues[0], session_id=S2, start=0)
    await _svc.rebuild(db_session, world.agent.id, S2)
    assert (world.agent.id, S1) in pending_rebuilds(db_session)
    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_rebuild_window_leaves_a_matched_window_alone(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=7)
    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _svc.rebuild_window(db_session, window.id) is None
    assert await _origin(db_session, window) is None


async def test_a_mark_goes_to_the_subagent_active_at_it(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[1], 1500)
    entry = await _entry(db_session, world, world.issues[0], start=7, end=1000)
    await _activity(db_session, entry, [(10, 900)])
    later = await _entry(db_session, world, world.issues[1], start=1400, end=2000, model="lab-model-2")
    await _activity(db_session, later, [(1490, 1900)], thread="sub-1", kind="subagent")

    main = await _svc.rebuild(db_session, world.agent.id, S1)

    assert main is not None
    sub = (
        await db_session.execute(
            select(AgentWorkSession).where(
                AgentWorkSession.external_session_id == S1, AgentWorkSession.thread == "sub-1"
            )
        )
    ).scalar_one()
    assert (await _links(db_session, sub))[world.issues[1].id].via_mark
    main_links = await _links(db_session, main)
    assert main_links[world.issues[0].id].via_mark
    assert world.issues[1].id not in main_links or not main_links[world.issues[1].id].via_mark


async def test_a_matching_rebuild_reads_at_most_nine_times(db_session: AsyncSession, world: World) -> None:
    for n in range(3):
        window = await _window(db_session, world, f"awm-conn-q{n}")
        await _mark(db_session, window, world.issues[n], 5 + n * 600)
        await _entry(db_session, world, world.issues[n], start=7 + n * 600, end=500 + n * 600, model=f"m{n}")

    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, S1)
    assert len(_reads(statements)) <= 9, _reads(statements)

    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, S1)
    assert len(_reads(statements)) <= 9


async def test_the_refresh_rebuilds_a_matched_windows_session(db_session: AsyncSession, world: World) -> None:
    from specivo.core.utils import utcnow
    from specivo.tasks.agent_sessions import refresh_active

    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=7)
    await _svc.rebuild(db_session, world.agent.id, S1)
    window.last_activity_at = utcnow()
    await db_session.commit()

    assert await refresh_active(db_session) >= 1

    main = await _main(db_session, world.agent)
    assert main is not None and main.last_activity_at == window.last_activity_at
    assert await _connections(db_session, window) == {(S1, "marks", 1)}
    assert await _origin(db_session, window) is None


async def test_the_mcp_tool_says_how_the_connection_is_matched(db_session: AsyncSession, world: World) -> None:
    from specivo.mcp.tools.agent_sessions import _describe

    window = await _window(db_session, world)
    assert "matched: connection only" in await _describe(db_session, world.agent, window)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=7)
    await _svc.rebuild(db_session, world.agent.id, S1)

    text = await _describe(db_session, world.agent, window)
    assert f"matched: matched by issue marks (1 mark) -> client session {S1}" in text


# ---------------------------------------------------------------------------
# The pure rules
# ---------------------------------------------------------------------------


def _ev(window: int, issue: int, seconds: float, session: str, tool: str = "claude-code") -> MarkEvidence:
    return MarkEvidence(window, issue, _at(seconds), session, tool)


async def test_match_windows_rules() -> None:
    prefixes = ("claude-code", "codex")
    names = {1: "claude-code", 2: "claude-code", 3: "codex-mcp-client", 4: None}
    matches = match_windows(
        [
            _ev(1, 10, 0, S1),
            _ev(1, 11, 60, S1),
            _ev(2, 10, 0, S1),
            _ev(2, 10, 0, S2),  # ambiguous: blocks both on window 2
            _ev(2, 11, 600, S1),
            _ev(3, 10, 0, S1, tool="claude-code"),  # another tool's evidence
            _ev(4, 10, 0, S1),
            _ev(4, 12, 900, S2),
        ],
        names,
        prefixes,
    )
    assert set(matches) == {1, 4}
    assert matches[1].evidence(S1) == 2
    assert set(matches[4].sessions) == {S1, S2}


async def test_marks_for_splits_a_shared_window() -> None:
    matches = match_windows([_ev(4, 10, 0, S1), _ev(4, 10, 900, S2), _ev(5, 10, 0, S1)], {}, ())
    marks = [MarkSource(4, 1, 10, _at(0), _at(900)), MarkSource(5, 1, 12, _at(30), _at(40))]
    one = marks_for(S1, marks, matches)
    assert one == [MarkSource(4, 1, 10, _at(0), _at(0)), MarkSource(5, 1, 12, _at(30), _at(40))]
    assert marks_for(S2, marks, matches) == [MarkSource(4, 1, 10, _at(900), _at(900))]


# ---------------------------------------------------------------------------
# Review cases
# ---------------------------------------------------------------------------


async def test_a_second_session_sharing_the_window_queues_the_first(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[1], 1805)
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7, end=1700)
    await _svc.rebuild(db_session, world.agent.id, S1)
    first = await _main(db_session, world.agent, S1)
    assert first is not None
    # Alone on the window, S1 had every mark of it.
    assert world.issues[1].id in await _links(db_session, first)

    await _entry(db_session, world, world.issues[1], session_id=S2, start=1807, end=3000)
    await _svc.rebuild(db_session, world.agent.id, S2)
    assert (world.agent.id, S1) in pending_rebuilds(db_session)
    await _svc.rebuild(db_session, world.agent.id, S1)

    first = await _main(db_session, world.agent, S1)
    assert first is not None
    assert world.issues[1].id not in await _links(db_session, first)
    # A shared window says nothing of either session's span: S1 ends with its own usage.
    assert first.last_activity_at == _at(1700)


async def test_a_shared_window_gives_each_session_the_steps_within_its_span(
    db_session: AsyncSession, world: World
) -> None:
    from specivo.models.agent_work_session import AgentWorkSessionConnection
    from specivo.services.security_audit_service import bounded_log

    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[1], 1805)
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7, end=1700)
    await _entry(db_session, world, world.issues[1], session_id=S2, start=1807, end=3000)
    for seconds in (100, 2000, 2100):
        db_session.add(
            bounded_log(
                {
                    "event_type": "resource_access",
                    "user_id": world.agent.id,
                    "project_id": None,
                    "agent_session_id": window.id,
                    "details": {"tool": "whoami", "source": "mcp"},
                    "created_at": _at(seconds),
                }
            )
        )
    await db_session.flush()
    for _ in range(2):
        await _svc.rebuild(db_session, world.agent.id, S1)
        await _svc.rebuild(db_session, world.agent.id, S2)

    first, second = await _main(db_session, world.agent, S1), await _main(db_session, world.agent, S2)
    assert first is not None and second is not None
    assert (first.step_count, second.step_count) == (1, 2)
    shared = (
        await db_session.execute(
            select(AgentWorkSessionConnection.shared).where(AgentWorkSessionConnection.agent_session_id == window.id)
        )
    ).scalars()
    assert list(shared) == [True, True]


async def test_declaring_an_id_drops_the_windows_match_by_marks(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=S1, start=7)
    await _svc.rebuild(db_session, world.agent.id, S1)
    assert await _connections(db_session, window) == {(S1, "marks", 1)}

    await _sessions.set_external(db_session, window.id, world.agent, "awm-declared-later", None)

    assert await _connections(db_session, window) == {("awm-declared-later", "declared", 0)}
    assert (world.agent.id, S1) in pending_rebuilds(db_session)
    first = await _svc.rebuild(db_session, world.agent.id, S1)
    assert first is not None
    assert not (await _links(db_session, first))[world.issues[0].id].via_mark


async def test_activity_on_an_issue_taken_from_an_overlapping_window_is_no_evidence(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 1000)
    # S2's usage got the issue by time overlap at ingest: its activity must not explain the mark.
    entry = await _entry(db_session, world, world.issues[0], session_id=S2, start=0, end=2000, method="mcp_session")
    await _activity(db_session, entry, [(900, 1100)])

    await _svc.rebuild(db_session, world.agent.id, S2)

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_a_mark_on_another_issue_than_the_active_subagents_stays_on_the_main_row(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[2], 1500)
    await _entry(db_session, world, world.issues[0], start=7, end=1000)
    later = await _entry(db_session, world, world.issues[1], start=1400, end=2000, model="lab-model-2")
    await _activity(db_session, later, [(1490, 1900)], thread="sub-2", kind="subagent")

    main = await _svc.rebuild(db_session, world.agent.id, S1)

    assert main is not None
    assert (await _links(db_session, main))[world.issues[2].id].via_mark


async def test_a_hermes_window_never_matches_a_claude_code_session(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world, client="hermes-agent")
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], start=7)

    await _svc.rebuild(db_session, world.agent.id, S1)

    assert await _connections(db_session, window) == {(None, "origin", 0)}


# ---------------------------------------------------------------------------
# One session tree on one connection
# ---------------------------------------------------------------------------


def _writes(statements: list[str]) -> list[str]:
    return [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]


async def _settle(db: AsyncSession, w: World, order: list[str], everyone: list[str] | None = None) -> None:
    """Rebuild the sessions in *order* (those whose data came in), then the ones those rebuilds queue,
    until the queue is empty; then a rebuild of *everyone* (default *order*) writes nothing."""
    seen = len(pending_rebuilds(db))
    queue = list(order)
    for _step in range(30):
        if not queue:
            break
        external = queue.pop(0)
        await _svc.rebuild(db, w.agent.id, external)
        queued = pending_rebuilds(db)[seen:]
        seen += len(queued)
        queue += [e for user_id, e in queued if user_id == w.agent.id and e not in queue]
    assert queue == []
    with _statements(db) as statements:
        for external in everyone or order:
            await _svc.rebuild(db, w.agent.id, external)
    assert _writes(statements) == []


@pytest.mark.parametrize("order", [[PARENT, CHILD], [CHILD, PARENT]])
async def test_a_parent_and_its_child_on_one_connection_match_the_parent(
    db_session: AsyncSession, world: World, order: list[str]
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=PARENT, start=0, end=900)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)

    await _settle(db_session, world, order)

    assert await _connections(db_session, window) == {(PARENT, "marks", 1)}
    assert await _origin(db_session, window) is None
    parent = await _main(db_session, world.agent, PARENT)
    child = await _main(db_session, world.agent, CHILD)
    assert parent is not None and child is not None
    assert child.parent_id == parent.id and child.root_id == parent.id
    assert (await _links(db_session, parent))[world.issues[0].id].via_mark
    # The child keeps its own evidence, not the mark.
    child_link = (await _links(db_session, child))[world.issues[0].id]
    assert child_link.via_usage and not child_link.via_mark


async def test_a_child_built_before_its_parents_row_blocks_until_the_parent_is_built(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=PARENT, start=0, end=900)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)

    await _svc.rebuild(db_session, world.agent.id, CHILD)

    # The parent has no row yet (its own data queued it): the child does not take the window meanwhile.
    assert await _connections(db_session, window) == {(None, "origin", 0)}
    await _svc.rebuild(db_session, world.agent.id, PARENT)
    assert await _connections(db_session, window) == {(PARENT, "marks", 1)}


async def test_new_child_evidence_queues_the_ancestor_that_owns_the_window(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=PARENT, start=0, end=900)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _settle(db_session, world, [PARENT, CHILD])
    assert await _connections(db_session, window) == {(PARENT, "marks", 1)}

    # A later mark only the child explains: the window's owner stays the parent, whose share grows.
    await _mark(db_session, window, world.issues[1], 1500)
    await _entry(db_session, world, world.issues[1], session_id=CHILD, start=1490, end=1800, parent=PARENT, model="m2")
    await _settle(db_session, world, [CHILD], [PARENT, CHILD])

    assert await _connections(db_session, window) == {(PARENT, "marks", 2)}
    parent = await _main(db_session, world.agent, PARENT)
    assert parent is not None and parent.last_activity_at >= _at(1500)
    assert (await _links(db_session, parent))[world.issues[1].id].via_mark


async def test_two_siblings_at_different_times_match_their_parent(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[1], 1500)
    await _entry(db_session, world, world.issues[2], session_id=PARENT, start=5000, end=5600)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _entry(db_session, world, world.issues[1], session_id=SIBLING, start=1490, end=1800, parent=PARENT)

    await _settle(db_session, world, [SIBLING, PARENT, CHILD])

    assert await _connections(db_session, window) == {(PARENT, "marks", 2)}


async def test_siblings_of_a_parent_without_data_stay_connection_only(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _entry(db_session, world, world.issues[0], session_id=SIBLING, start=0, end=700, parent=PARENT)

    await _settle(db_session, world, [CHILD, SIBLING], [CHILD, SIBLING, PARENT])

    # The parent is only a name the children give: no row of its own, so no owner of the window.
    assert await _connections(db_session, window) == {(None, "origin", 0)}
    assert await _main(db_session, world.agent, PARENT) is None


async def test_a_child_that_names_another_parent_later_unmatches_the_first(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=PARENT, start=0, end=900)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _settle(db_session, world, [CHILD, PARENT])
    assert await _connections(db_session, window) == {(PARENT, "marks", 1)}

    # A newer entry of the child names another parent: parent and child are two trees now.
    await _entry(db_session, world, world.issues[2], session_id=CHILD, start=2000, end=2100, parent=S2, model="m2")
    await _settle(db_session, world, [CHILD], [CHILD, PARENT])

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_a_parent_of_another_tool_does_not_take_its_childrens_window(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[2], session_id=PARENT, start=5000, end=5600, tool="codex")
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _entry(db_session, world, world.issues[0], session_id=SIBLING, start=0, end=700, parent=PARENT)

    await _settle(db_session, world, [PARENT, CHILD, SIBLING])

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_two_siblings_on_one_connection_match_their_parent(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    # The parent itself worked elsewhere, outside the window's time: only its children bring the window in.
    await _entry(db_session, world, world.issues[2], session_id=PARENT, start=5000, end=5600)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _entry(db_session, world, world.issues[0], session_id=SIBLING, start=0, end=700, parent=PARENT)

    await _settle(db_session, world, [CHILD, SIBLING, PARENT])

    assert await _connections(db_session, window) == {(PARENT, "marks", 1)}
    parent = await _main(db_session, world.agent, PARENT)
    assert parent is not None
    assert (await _links(db_session, parent))[world.issues[0].id].via_mark
    for external in (CHILD, SIBLING):
        row = await _main(db_session, world.agent, external)
        assert row is not None and row.parent_id == parent.id
        assert not (await _links(db_session, row))[world.issues[0].id].via_mark


async def test_children_of_two_parents_on_one_issue_still_block(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[2], session_id=PARENT, start=5000, end=5600)
    await _entry(db_session, world, world.issues[2], session_id=S2, start=5000, end=5600)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _entry(db_session, world, world.issues[0], session_id=SIBLING, start=0, end=700, parent=S2)

    await _settle(db_session, world, [CHILD, SIBLING, PARENT, S2])

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_a_childs_own_mark_and_a_shared_one_go_to_the_parent(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[1], 1500)
    await _entry(db_session, world, world.issues[0], session_id=PARENT, start=0, end=900)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    # Only the child explains the second mark.
    await _entry(db_session, world, world.issues[1], session_id=CHILD, start=1490, end=1800, parent=PARENT, model="m2")

    await _settle(db_session, world, [CHILD, PARENT])

    # One connection of one run: the lowest common ancestor of every resolved mark takes them all.
    assert await _connections(db_session, window) == {(PARENT, "marks", 2)}
    parent = await _main(db_session, world.agent, PARENT)
    assert parent is not None
    links = await _links(db_session, parent)
    assert links[world.issues[0].id].via_mark and links[world.issues[1].id].via_mark


async def test_another_trees_session_on_a_shared_mark_blocks_the_whole_tree(
    db_session: AsyncSession, world: World
) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _mark(db_session, window, world.issues[1], 1500)
    await _entry(db_session, world, world.issues[0], session_id=PARENT, start=0, end=900)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    await _entry(db_session, world, world.issues[0], session_id=S2, start=0, end=300)
    await _entry(db_session, world, world.issues[1], session_id=CHILD, start=1490, end=1800, parent=PARENT, model="m2")

    await _settle(db_session, world, [CHILD, PARENT, S2])

    assert await _connections(db_session, window) == {(None, "origin", 0)}


async def test_a_parent_and_child_rebuild_reads_at_most_nine_times(db_session: AsyncSession, world: World) -> None:
    window = await _window(db_session, world)
    await _mark(db_session, window, world.issues[0], 5)
    await _entry(db_session, world, world.issues[0], session_id=PARENT, start=0, end=900)
    await _entry(db_session, world, world.issues[0], session_id=CHILD, start=3, end=600, parent=PARENT)
    with _statements(db_session) as statements:
        await _svc.rebuild(db_session, world.agent.id, CHILD)
    assert len(_reads(statements)) <= 9, _reads(statements)
    # The parent's first rebuild also hangs the child below it (a placement read of its own).
    await _svc.rebuild(db_session, world.agent.id, PARENT)

    for external in (PARENT, CHILD):
        with _statements(db_session) as statements:
            await _svc.rebuild(db_session, world.agent.id, external)
        assert len(_reads(statements)) <= 9, _reads(statements)


async def test_session_tree_common_ancestor() -> None:
    tree = SessionTree({"c1": "p", "c2": "p", "g": None, "p": "g", "x": None, "a": "b", "b": "a"})
    assert tree.common_ancestor(["c1"]) == "c1"
    assert tree.common_ancestor(["c1", "p"]) == "p"
    assert tree.common_ancestor(["c1", "c2"]) == "p"
    assert tree.common_ancestor(["c1", "g"]) == "g"
    assert tree.common_ancestor(["c1", "x"]) is None
    # A loop is not trusted, nor a session below one.
    assert tree.chain("a") is None
    assert tree.common_ancestor(["a", "b"]) is None
    assert tree.top("c1") == "g" and tree.top("a") == "a"


async def test_match_windows_resolves_within_one_tree() -> None:
    prefixes = ("claude-code", "codex")
    names = {1: "claude-code", 2: "claude-code", 3: "claude-code"}
    tree = SessionTree({"c1": "p", "c2": "p", "o": None}, {"p": "claude-code"})
    matches = match_windows(
        [
            # Window 1: parent and child at once, then the child alone: all to the parent.
            _ev(1, 10, 0, "p"),
            _ev(1, 10, 0, "c1"),
            _ev(1, 11, 600, "c1"),
            # Window 2: two siblings at once: their parent.
            _ev(2, 10, 0, "c1"),
            _ev(2, 10, 0, "c2"),
            # Window 3: a child and a session of another tree at once block the tree, also its own mark.
            _ev(3, 10, 0, "c1"),
            _ev(3, 10, 0, "o"),
            _ev(3, 11, 600, "c2"),
        ],
        names,
        prefixes,
        tree,
    )
    assert set(matches) == {1, 2}
    assert dict(matches[1].sessions) == {"p": frozenset({(10, _at(0)), (11, _at(600))})}
    assert dict(matches[2].sessions) == {"p": frozenset({(10, _at(0))})}
    siblings = [_ev(2, 10, 0, "c1"), _ev(2, 10, 0, "c2")]
    # A parent of another tool, or one without a row (no tool known), owns nothing it has no evidence for.
    assert match_windows(siblings, names, prefixes, SessionTree({"c1": "p", "c2": "p"}, {"p": "codex"})) == {}
    assert match_windows(siblings, names, prefixes, SessionTree({"c1": "p", "c2": "p"})) == {}
