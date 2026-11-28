"""Agent sessions read model: the backfill of data stored before the read model existed.

The backfill adds the one issue mark each old connection window kept,
rebuilds every client session of the usage entries and of the declaring
windows, gives each unmatched agent window its "connection only" row, and
rebuilds rows of an older projection version. It is safe to run again,
resumes from its stored cursor after a crash, and a dry run writes nothing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.cli import rebuild_agent_sessions as cli
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import (
    AgentSessionMark,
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
from specivo.models.setting import Setting
from specivo.models.user import User
from specivo.services import agent_work_session_backfill as bf
from specivo.services.agent_work_session_backfill import (
    CURSOR_KEY,
    MARKER_KEY,
    BackfillCounts,
    backfill,
    enqueue_backfill_if_behind,
    read_model_rebuilding,
    stored_version,
)
from specivo.services.agent_work_session_service import PROJECTION_VERSION, AgentWorkSessionService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.tasks import agent_sessions as tasks
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

DAY = date(2026, 11, 20)
T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
SESSION = "awbf-session-1"


@dataclass
class World:
    agent: User
    key: ApiKey
    project: Project
    issues: list[Issue]
    hidden: Issue


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> AsyncIterator[World]:
    status = StatusFactory.build(name="Awbf Open")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Awbf Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Awbf Normal")
    project = ProjectFactory.build(key="AWBFVIS", identifier="awbfvis", is_public=False)
    hidden_project = ProjectFactory.build(key="AWBFHID", identifier="awbfhid", is_public=False)
    agent = ServiceAccountFactory.build(login="awbf_agent", status="active")
    db_session.add_all([tracker, priority, project, hidden_project, agent])
    await db_session.flush()
    role = Role(
        name="Awbf Reporter",
        permissions=["view_issues", "log_ai_usage", "view_ai_usage"],
        builtin=0,
        issues_visibility="default",
    )
    db_session.add(role)
    await db_session.flush()
    member = Member(project_id=project.id, user_id=agent.id)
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

    issues = [_issue(project, f"Awbf issue {n}") for n in range(8)]
    hidden = _issue(hidden_project, "Awbf hidden")
    db_session.add_all([*issues, hidden])
    await db_session.flush()
    key, _raw = await ApiKeyService().create_key(db_session, user_id=agent.id, name="awbf-key")
    await db_session.commit()
    clear_role_cache(db_session)
    bf._forget_marker_cache()
    yield World(agent, key, project, issues, hidden)
    clear_role_cache(db_session)
    bf._forget_marker_cache()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _factory(session: AsyncSession) -> Any:
    """A session factory that hands out the test's rolled-back session (commits release savepoints)."""

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        yield session

    return _session


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def _entry(
    db: AsyncSession,
    w: World,
    issue: Issue | None,
    *,
    session_id: str = SESSION,
    user: User | None = None,
    start_min: int = 0,
    end_min: int = 60,
    method: str = "explicit",
) -> AiUsageEntry:
    user = user or w.agent
    entry = AiUsageEntry(
        project_id=w.project.id if issue is not None else None,
        issue_id=issue.id if issue is not None else None,
        user_id=user.id,
        reporter_user_id=user.id,
        source="manual",
        attribution_method=method,
        tool_slug="claude-code",
        provider="testlab",
        model="lab-model-1",
        usage_date=DAY,
        started_at=T0 + timedelta(minutes=start_min),
        ended_at=T0 + timedelta(minutes=end_min),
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
    )
    db.add(entry)
    await db.flush()
    return entry


async def _activity(db: AsyncSession, entry: AiUsageEntry, *, thread: str, kind: str = "subagent") -> None:
    key = hashlib.sha256(f"{entry.id}|{thread}|{kind}".encode()).hexdigest()
    db.add(
        AgentWorkActivity(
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
            categories={"edit": {"count": 3, "seconds": 120}},
            timeline=[[_iso(T0 + timedelta(minutes=5)), _iso(T0 + timedelta(minutes=10)), "edit"]],
            details={},
            files_changed=1,
        )
    )
    await db.flush()


async def _shaped_session(db: AsyncSession, w: World, session_id: str = SESSION, threads: int = 30) -> None:
    """One client session with usage on eight issues and *threads* subagent threads."""
    entries = [
        await _entry(db, w, issue, session_id=session_id, start_min=10 * n, end_min=10 * n + 30)
        for n, issue in enumerate(w.issues)
    ]
    await _activity(db, entries[0], thread="main-hash", kind="main")
    for n in range(threads):
        await _activity(db, entries[n % len(entries)], thread=f"t{n:02d}")


async def _old_window(
    db: AsyncSession,
    w: World,
    *,
    issue: Issue | None,
    last_min: int = 60,
    external: str | None = None,
    user: User | None = None,
) -> AgentSession:
    """A connection window as stored before the read model: no row, no marks, only its last issue."""
    window = AgentSession(
        api_key_id=w.key.id,
        user_id=(user or w.agent).id,
        issue_id=issue.id if issue is not None else None,
        client_name="claude-code",
        client_version="2.1.0",
        client_type="mcp",
        client_kind="agent",
        external_session_id=external,
        started_at=T0,
        last_activity_at=T0 + timedelta(minutes=last_min),
    )
    db.add(window)
    await db.flush()
    return window


async def _rows(db: AsyncSession, user: User, session_id: str = SESSION) -> dict[str | None, AgentWorkSession]:
    result = await db.execute(
        select(AgentWorkSession)
        .where(AgentWorkSession.user_id == user.id, AgentWorkSession.external_session_id == session_id)
        .execution_options(populate_existing=True)
    )
    return {row.thread: row for row in result.scalars().all()}


async def _origin(db: AsyncSession, window: AgentSession) -> AgentWorkSession | None:
    return (
        await db.execute(
            select(AgentWorkSession)
            .where(AgentWorkSession.origin_session_id == window.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _linked_issues(db: AsyncSession, row_ids: list[int]) -> set[int | None]:
    result = await db.execute(
        select(AgentWorkSessionIssue.issue_id).where(AgentWorkSessionIssue.work_session_id.in_(row_ids))
    )
    return set(result.scalars().all())


async def _count(db: AsyncSession, model: Any) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


async def _snapshot(db: AsyncSession) -> tuple[int, int, int, int]:
    return (
        await _count(db, AgentWorkSession),
        await _count(db, AgentWorkSessionIssue),
        await _count(db, AgentWorkSessionConnection),
        await _count(db, AgentSessionMark),
    )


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


def _writes(statements: list[str]) -> list[str]:
    out = []
    for statement in statements:
        upper = statement.lstrip().upper()
        if "INTO SETTINGS" in upper or upper.startswith("DELETE FROM SETTINGS"):
            continue  # the run's own cursor and marker
        if upper.startswith(("INSERT", "UPDATE", "DELETE")) or (
            upper.startswith("WITH") and any(w in upper for w in ("INSERT INTO ", "UPDATE ", "DELETE FROM "))
        ):
            out.append(statement)
    return out


def _reads(statements: list[str]) -> list[str]:
    return [
        s
        for s in statements
        if s.lstrip().upper().split()[0] in {"SELECT", "WITH"} and not _writes([s]) and "pg_advisory" not in s
    ]


async def _apply(db: AsyncSession, **kw: Any) -> BackfillCounts:
    await db.commit()  # the run's read transactions end with a rollback: keep the test's sources
    return await backfill(_factory(db), apply=True, **kw)


# ---------------------------------------------------------------------------
# The real data shape
# ---------------------------------------------------------------------------


async def test_a_session_with_eight_issues_and_thirty_subagents_is_built(
    db_session: AsyncSession, world: World
) -> None:
    await _shaped_session(db_session, world)

    counts = await _apply(db_session)

    assert counts.finished and counts.failed == 0 and counts.sessions == 1
    rows = await _rows(db_session, world.agent)
    main = rows[None]
    subagents = [row for thread, row in rows.items() if thread is not None]
    assert len(subagents) == 30
    assert all(row.parent_id == main.id and row.root_id == main.id for row in subagents)
    assert main.child_count == 30 and main.projection_version == PROJECTION_VERSION
    linked = await _linked_issues(db_session, [row.id for row in rows.values()])
    assert linked == {issue.id for issue in world.issues}
    assert counts.rows_written > 0


async def test_running_it_twice_writes_nothing_the_second_time(db_session: AsyncSession, world: World) -> None:
    await _shaped_session(db_session, world)
    await _old_window(db_session, world, issue=world.issues[2], last_min=600)
    await _apply(db_session)
    before = await _snapshot(db_session)

    with _statements(db_session) as statements:
        counts = await _apply(db_session, restart=True)

    assert counts.finished and counts.failed == 0 and counts.rows_written == 0
    # The marks insert runs (ON CONFLICT DO NOTHING, no row); nothing else is written.
    assert [s for s in _writes(statements) if not s.startswith("INSERT INTO agent_session_marks")] == []
    assert await _snapshot(db_session) == before


async def test_a_run_killed_between_batches_finishes_without_duplicates(db_session: AsyncSession, world: World) -> None:
    for n in range(5):
        await _entry(db_session, world, world.issues[n], session_id=f"awbf-kill-{n}")

    class KilledError(Exception):
        pass

    async def die_after_first_batch(phase: str, counts: BackfillCounts) -> None:
        if phase == "sessions":
            raise KilledError

    with pytest.raises(KilledError):
        await _apply(db_session, batch_size=2, progress=die_after_first_batch)
    assert await stored_version(db_session) == 0
    cursor = bf.Cursor.load(await db_session.scalar(select(Setting.value).where(Setting.key == CURSOR_KEY)))
    assert cursor.phase == "sessions" and cursor.after == [world.agent.id, "awbf-kill-1"]

    counts = await _apply(db_session, batch_size=2)

    # It continued after the stored position: the first two sessions were not looked at again.
    assert counts.finished and counts.sessions == 3
    mains = (
        await db_session.execute(
            select(AgentWorkSession.external_session_id, func.count())
            .where(AgentWorkSession.user_id == world.agent.id, AgentWorkSession.thread.is_(None))
            .group_by(AgentWorkSession.external_session_id)
        )
    ).all()
    assert sorted(mains) == [(f"awbf-kill-{n}", 1) for n in range(5)]
    assert await stored_version(db_session) == PROJECTION_VERSION
    assert await db_session.scalar(select(Setting.value).where(Setting.key == CURSOR_KEY)) is None


@pytest.mark.parametrize("threads", [1, 40])
async def test_queries_per_client_session_are_constant(db_session: AsyncSession, world: World, threads: int) -> None:
    """One session adds the same reads whatever its threads: at most eight, the rebuild's budget."""
    await _shaped_session(db_session, world, "awbf-q-1", threads=threads)
    with _statements(db_session) as one:
        await _apply(db_session, restart=True)
    await db_session.execute(update(Setting).where(Setting.key == MARKER_KEY).values(value="0"))
    await _shaped_session(db_session, world, "awbf-q-2", threads=threads)
    with _statements(db_session) as two:
        await _apply(db_session, restart=True)

    per_session = len(_reads(two)) - len(_reads(one))
    assert per_session <= 8, _reads(two)
    assert len(_reads(one)) == EXPECTED_READS_ONE_SESSION, _reads(one)


#: Reads of a full run over one client session (any number of threads): the phases' pages, the rebuild's
#: eight reads, the cursor and marker reads. Constant: the same for 1 and for 40 threads.
EXPECTED_READS_ONE_SESSION = 11


# ---------------------------------------------------------------------------
# Old windows and their one mark
# ---------------------------------------------------------------------------


async def test_an_old_window_gets_its_last_issue_as_a_mark_and_a_connection_only_row(
    db_session: AsyncSession, world: World
) -> None:
    window = await _old_window(db_session, world, issue=world.issues[3], last_min=90)

    counts = await _apply(db_session)

    assert counts.marks == 1 and counts.windows == 1
    mark = await db_session.get(AgentSessionMark, (window.id, world.issues[3].id))
    assert mark is not None
    assert mark.first_marked_at == mark.last_marked_at == T0 + timedelta(minutes=90)
    row = await _origin(db_session, window)
    assert row is not None and row.identity == "connection"
    assert await _linked_issues(db_session, [row.id]) == {world.issues[3].id}


async def test_a_window_with_an_issue_the_account_can_no_longer_see_gets_no_mark_and_no_link(
    db_session: AsyncSession, world: World
) -> None:
    window = await _old_window(db_session, world, issue=world.hidden)

    counts = await _apply(db_session)

    assert counts.marks == 0
    assert await db_session.get(AgentSessionMark, (window.id, world.hidden.id)) is None
    row = await _origin(db_session, window)
    assert row is not None
    assert await _linked_issues(db_session, [row.id]) == set()


async def test_an_existing_mark_is_kept(db_session: AsyncSession, world: World) -> None:
    window = await _old_window(db_session, world, issue=world.issues[0], last_min=60)
    db_session.add(
        AgentSessionMark(
            agent_session_id=window.id,
            issue_id=world.issues[0].id,
            first_marked_at=T0,
            last_marked_at=T0 + timedelta(minutes=30),
            mark_count=4,
        )
    )
    await db_session.flush()

    counts = await _apply(db_session)

    assert counts.marks == 0
    mark = await db_session.get(AgentSessionMark, (window.id, world.issues[0].id), populate_existing=True)
    assert mark is not None and mark.mark_count == 4 and mark.first_marked_at == T0


async def test_an_old_window_whose_mark_lines_up_is_matched_to_its_client_session(
    db_session: AsyncSession, world: World
) -> None:
    # The reporter took the issue from the agent's own marking call; the window's last activity is in it.
    await _entry(db_session, world, world.issues[1], start_min=0, end_min=60, method="agent_log")
    window = await _old_window(db_session, world, issue=world.issues[1], last_min=30)

    counts = await _apply(db_session)

    assert counts.failed == 0
    assert await _origin(db_session, window) is None
    main = (await _rows(db_session, world.agent))[None]
    connections = (
        (
            await db_session.execute(
                select(AgentWorkSessionConnection.match).where(
                    AgentWorkSessionConnection.work_session_id == main.id,
                    AgentWorkSessionConnection.agent_session_id == window.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert connections == ["marks"]


async def test_a_declaring_window_without_usage_gets_its_declared_row(db_session: AsyncSession, world: World) -> None:
    window = await _old_window(db_session, world, issue=world.issues[4], external="awbf-declared")

    counts = await _apply(db_session)

    assert counts.sessions == 1
    rows = await _rows(db_session, world.agent, "awbf-declared")
    assert set(rows) == {None} and rows[None].identity == "declared"
    assert await _linked_issues(db_session, [rows[None].id]) == {world.issues[4].id}
    assert await _origin(db_session, window) is None


async def test_sessions_of_a_deactivated_account_are_built(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, world.issues[0])
    world.agent.status = "deactivated"
    await db_session.flush()

    counts = await _apply(db_session)

    assert counts.sessions == 1
    assert set(await _rows(db_session, world.agent)) == {None}


async def test_rows_of_an_older_version_whose_sources_are_gone_are_removed(
    db_session: AsyncSession, world: World
) -> None:
    await _entry(db_session, world, world.issues[0], session_id="awbf-gone")
    await AgentWorkSessionService().rebuild(db_session, world.agent.id, "awbf-gone")
    await db_session.execute(update(AgentWorkSession).values(projection_version=0))
    await db_session.execute(delete(AiUsageEntry).where(AiUsageEntry.external_session_id == "awbf-gone"))

    counts = await _apply(db_session)

    assert counts.stale == 1
    assert await _rows(db_session, world.agent, "awbf-gone") == {}


async def test_webhook_windows_and_windows_with_marks_get_no_mark_from_their_issue(
    db_session: AsyncSession, world: World
) -> None:
    webhook = await _old_window(db_session, world, issue=world.issues[0])
    webhook.client_type = "webhook"
    webhook.api_key_id = None
    recent = await _old_window(db_session, world, issue=world.issues[1])
    # Opened after the marks table existed: its issue is the current-issue hint, its marks are its own.
    await AgentWorkSessionService().record_mark(db_session, recent.id, world.issues[2], at=T0)
    await db_session.flush()

    counts = await _apply(db_session)

    assert counts.marks == 0
    assert await db_session.get(AgentSessionMark, (webhook.id, world.issues[0].id)) is None
    assert await db_session.get(AgentSessionMark, (recent.id, world.issues[1].id)) is None


async def test_a_window_that_already_had_its_row_gets_the_link_of_its_new_mark(
    db_session: AsyncSession, world: World
) -> None:
    window = await _old_window(db_session, world, issue=world.issues[5])
    await AgentWorkSessionService().open_connection_row(db_session, window)
    row = await _origin(db_session, window)
    assert row is not None and row.projection_version == PROJECTION_VERSION

    counts = await _apply(db_session)

    assert counts.marks == 1 and counts.windows == 1
    assert await _linked_issues(db_session, [row.id]) == {world.issues[5].id}


async def test_a_stale_connection_row_of_a_window_that_declared_an_id_since_goes_to_its_session(
    db_session: AsyncSession, world: World
) -> None:
    window = await _old_window(db_session, world, issue=None)
    await AgentWorkSessionService().open_connection_row(db_session, window)
    row = await _origin(db_session, window)
    assert row is not None
    row_id = row.id
    await db_session.execute(update(AgentWorkSession).values(projection_version=0))
    window.external_session_id = "awbf-late"
    await db_session.flush()

    counts = await _apply(db_session)

    assert counts.failed == 0
    rows = await _rows(db_session, world.agent, "awbf-late")
    # The window's row became its declared session's main row, in place.
    assert rows[None].id == row_id and rows[None].projection_version == PROJECTION_VERSION
    assert await _count(db_session, AgentWorkSession) == 1


async def test_a_failed_rebuild_is_retried_once_at_the_end(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _entry(db_session, world, world.issues[0], session_id="awbf-flaky")
    await _entry(db_session, world, world.issues[1], session_id="awbf-broken")
    real = AgentWorkSessionService.rebuild
    calls: dict[str, int] = {}

    async def flaky(self: Any, session: AsyncSession, user_id: int, external: str) -> Any:
        calls[external] = calls.get(external, 0) + 1
        if external == "awbf-broken" or calls[external] == 1:
            raise RuntimeError("boom")
        return await real(self, session, user_id, external)

    monkeypatch.setattr(AgentWorkSessionService, "rebuild", flaky)
    counts = await _apply(db_session)

    assert calls == {"awbf-flaky": 2, "awbf-broken": 2}
    assert counts.failed == 1 and counts.finished
    assert set(await _rows(db_session, world.agent, "awbf-flaky")) == {None}
    # The marker is set anyway: one bad session must not rerun the whole backfill on every start.
    assert await stored_version(db_session) == PROJECTION_VERSION


async def test_a_stored_cursor_of_the_wrong_shape_starts_its_step_over(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, None, session_id="awbf-cursor")
    db_session.add(
        Setting(key=CURSOR_KEY, value=json.dumps({"version": PROJECTION_VERSION, "phase": "sessions", "after": ["x"]}))
    )
    await db_session.flush()
    assert bf.Cursor.load("not json") == bf.Cursor()

    counts = await _apply(db_session)

    assert counts.finished and counts.sessions == 1


# ---------------------------------------------------------------------------
# Dry run, scope and marker
# ---------------------------------------------------------------------------


async def test_a_dry_run_writes_nothing_and_counts(db_session: AsyncSession, world: World) -> None:
    await _shaped_session(db_session, world, threads=3)
    await _old_window(db_session, world, issue=world.issues[2], last_min=600)
    await _old_window(db_session, world, issue=world.hidden, last_min=600)
    before = await _snapshot(db_session)
    await db_session.commit()

    with _statements(db_session) as statements:
        counts = await backfill(_factory(db_session))

    control = ("SELECT", "WITH", "SET TRANSACTION", "SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")
    assert [s for s in statements if not s.lstrip().upper().startswith(control)] == []
    assert _writes(statements) == []
    assert await _snapshot(db_session) == before
    assert (counts.marks, counts.sessions, counts.sessions_without_row, counts.windows, counts.stale) == (1, 1, 1, 2, 0)
    assert await stored_version(db_session) == 0


async def test_a_scoped_run_builds_one_account_and_sets_no_marker(db_session: AsyncSession, world: World) -> None:
    other = ServiceAccountFactory.build(login="awbf_other", status="active")
    db_session.add(other)
    await db_session.flush()
    await _entry(db_session, world, None, session_id="awbf-mine")
    await _entry(db_session, world, None, session_id="awbf-theirs", user=other)

    counts = await _apply(db_session, user_id=world.agent.id)

    assert counts.finished and counts.sessions == 1
    assert set(await _rows(db_session, world.agent, "awbf-mine")) == {None}
    assert await _rows(db_session, other, "awbf-theirs") == {}
    assert await stored_version(db_session) == 0
    assert await db_session.scalar(select(Setting.value).where(Setting.key == CURSOR_KEY)) is None


async def test_since_skips_older_sources(db_session: AsyncSession, world: World) -> None:
    await _entry(db_session, world, None, session_id="awbf-old")

    counts = await _apply(db_session, since=DAY + timedelta(days=1))

    assert counts.sessions == 0
    assert await _rows(db_session, world.agent, "awbf-old") == {}


async def test_a_full_run_sets_the_marker_and_the_list_notice_goes(db_session: AsyncSession, world: World) -> None:
    assert await read_model_rebuilding(db_session) is True

    await _apply(db_session)

    assert await stored_version(db_session) == PROJECTION_VERSION
    assert await read_model_rebuilding(db_session) is False
    # Once seen current, the process asks no more.
    with _statements(db_session) as statements:
        assert await read_model_rebuilding(db_session) is False
    assert statements == []


# ---------------------------------------------------------------------------
# Start-up hand-off and the task
# ---------------------------------------------------------------------------


async def test_the_start_queues_the_task_once_while_the_marker_is_behind(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued: list[dict[str, Any]] = []
    monkeypatch.setattr(tasks.backfill_agent_work_sessions, "apply_async", lambda **kw: queued.append(kw))

    await db_session.commit()
    assert await enqueue_backfill_if_behind(db_session) is True
    assert await enqueue_backfill_if_behind(db_session) is False  # another web worker starting
    assert len(queued) == 1

    await _apply(db_session)
    from specivo.core.redis import get_redis

    await (await get_redis()).delete(bf.ENQUEUE_KEY)
    assert await enqueue_backfill_if_behind(db_session) is False
    assert len(queued) == 1


async def test_a_failing_broker_never_fails_the_start(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**_kw: Any) -> None:
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks.backfill_agent_work_sessions, "apply_async", broken)

    assert await enqueue_backfill_if_behind(db_session) is False


async def test_the_task_works_in_slices_until_the_marker_is_current(
    db_session: AsyncSession, db_engine: AsyncEngine, world: World
) -> None:
    await _entry(db_session, world, world.issues[0], session_id="awbf-slice-1")
    await _entry(db_session, world, world.issues[1], session_id="awbf-slice-2")
    factory = _factory(db_session)
    await db_session.commit()

    # Out of time at once: still one item per page, so every slice makes progress.
    assert await tasks.run_backfill_slice(db_engine, factory, 0) == "continue"
    assert set(await _rows(db_session, world.agent, "awbf-slice-1")) == {None}
    assert await _rows(db_session, world.agent, "awbf-slice-2") == {}
    assert await tasks.run_backfill_slice(db_engine, factory, 60) == "finished"
    assert set(await _rows(db_session, world.agent, "awbf-slice-2")) == {None}
    assert await tasks.run_backfill_slice(db_engine, factory, 60) == "current"
    from specivo.core.redis import get_redis

    assert await (await get_redis()).ttl(bf.ENQUEUE_KEY) > 0  # each slice keeps the chain's key alive


@pytest.mark.parametrize(
    ("outcome", "errors", "expected"),
    [
        ("continue", 0, {"countdown": tasks.BACKFILL_NEXT_SLICE_SECONDS}),
        ("busy", 0, {"countdown": tasks.BACKFILL_BUSY_RETRY_SECONDS}),
        ("error", 1, {"countdown": 2 * tasks.BACKFILL_ERROR_RETRY_SECONDS, "kwargs": {"errors": 2}}),
        ("error", tasks.BACKFILL_MAX_ERRORS - 1, None),
        ("finished", 0, None),
        ("current", 0, None),
    ],
)
async def test_the_next_slice_is_queued_for_each_outcome(
    monkeypatch: pytest.MonkeyPatch, outcome: str, errors: int, expected: dict[str, Any] | None
) -> None:
    queued: list[dict[str, Any]] = []

    def record(**kw: Any) -> None:
        kw.pop("retry")
        queued.append(kw)

    monkeypatch.setattr(tasks.backfill_agent_work_sessions, "apply_async", record)
    tasks.queue_next_slice(outcome, errors)
    assert queued == ([expected] if expected else [])


async def test_a_failing_broker_never_breaks_the_slice(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_kw: Any) -> None:
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks.backfill_agent_work_sessions, "apply_async", broken)
    tasks.queue_next_slice("continue", 0)


async def test_the_task_waits_while_another_run_holds_the_lock(
    db_session: AsyncSession, db_engine: AsyncEngine, world: World
) -> None:
    from specivo.core.locks import try_advisory_lock

    async with try_advisory_lock(db_engine, bf.BACKFILL_LOCK_NAMESPACE, 0) as acquired:
        assert acquired
        assert await tasks.run_backfill_slice(db_engine, _factory(db_session), 60) == "busy"


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


async def test_the_command_line_dry_run_and_apply(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import specivo.core.database as database

    await _entry(db_session, world, world.issues[0])
    await db_session.commit()
    monkeypatch.setattr(database, "get_session_factory", lambda: _factory(db_session))
    monkeypatch.setattr(database, "get_engine", lambda: db_engine)
    caplog.set_level("INFO", logger="specivo.cli.rebuild_agent_sessions")

    args = cli.build_parser().parse_args(["--user", "AWBF_AGENT"])
    assert args.apply is False and args.user == "AWBF_AGENT"
    assert await cli._main(apply=False, login=args.user, since=None, batch_size=500, restart=False) == 0
    assert "Dry run: nothing was changed" in caplog.text
    await db_session.refresh(world.agent)  # the dry run's read-only transactions end with a rollback
    assert await _rows(db_session, world.agent) == {}

    assert await cli._main(apply=True, login=None, since=None, batch_size=500, restart=False) == 0
    assert "Client sessions rebuilt:          1" in caplog.text
    assert set(await _rows(db_session, world.agent)) == {None}
    assert await cli._main(apply=True, login="nobody-here", since=None, batch_size=500, restart=False) == 1
    from specivo.core.locks import try_advisory_lock

    async with try_advisory_lock(db_engine, bf.BACKFILL_LOCK_NAMESPACE, 0) as acquired:
        assert acquired
        busy = await cli._main(apply=True, login=None, since=None, batch_size=500, restart=False)
    assert busy == cli.EXIT_BUSY


async def test_the_parser_reads_every_option() -> None:
    args = cli.build_parser().parse_args(
        ["--apply", "--user", "alex", "--since", "2026-11-01", "--batch-size", "50", "--restart"]
    )
    assert (args.apply, args.user, args.since, args.batch_size, args.restart) == (
        True,
        "alex",
        date(2026, 11, 1),
        50,
        True,
    )
    lines = cli.summary_lines(BackfillCounts(sessions=3, finished=False), apply=True)
    assert "Client sessions rebuilt:          3" in lines and lines[-1].startswith("Stopped before the end")
