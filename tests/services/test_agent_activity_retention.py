"""Agent work activity retention: the cutoff, the batched purge, its audit row, and the rebuilds after it.

The purge deletes rows dated before the cutoff (today minus
``AGENT_ACTIVITY_RETENTION_DAYS``), oldest first and batch by batch, and
nothing with ``0``. A rebuild after it builds a session from what is left:
the usage entries keep its rows, links and projection current, and the
subagent rows of purged activity go.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import Settings, get_settings
from specivo.core.utils import utcnow
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import AgentWorkSession, AgentWorkSessionIssue
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.project import Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.agent_activity_retention import (
    activity_cutoff,
    purge_batch_statement,
    purge_expired_activities,
)
from specivo.services.agent_work_session_service import PROJECTION_VERSION, AgentWorkSessionService
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory

pytestmark = [pytest.mark.service]

RETENTION = 30


def _today() -> date:
    return utcnow().date()


@pytest_asyncio.fixture
async def agent(db_session: AsyncSession) -> User:
    user: User = ServiceAccountFactory.build(login="awret_agent", status="active")
    db_session.add(user)
    await db_session.commit()
    return user


async def _entry(db: AsyncSession, user: User, day: date, session_id: str) -> AiUsageEntry:
    start = datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC)
    entry = AiUsageEntry(
        user_id=user.id,
        reporter_user_id=user.id,
        source="manual",
        tool_slug="claude-code",
        provider="testlab",
        model="lab-model-1",
        usage_date=day,
        started_at=start,
        ended_at=start + timedelta(hours=1),
        request_count=1,
        input=1000,
        output=100,
        cost_type="api",
        priced_at=start,
        marginal_amount=Decimal("0.10"),
        marginal_currency="USD",
        cost_basis="calculated",
        external_session_id=session_id,
    )
    db.add(entry)
    await db.flush()
    return entry


def _activity(entry: AiUsageEntry, thread: str | None, kind: str = "main") -> AgentWorkActivity:
    key = hashlib.sha256(f"awret|{entry.id}|{thread}".encode()).hexdigest()
    start = entry.started_at or datetime.now(UTC)
    return AgentWorkActivity(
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
        timeline=[
            [
                (start + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                (start + timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
                "edit",
            ]
        ],
        details={},
        files_changed=1,
    )


async def _days_stored(db: AsyncSession, user: User) -> list[date]:
    rows = await db.scalars(
        select(AgentWorkActivity.usage_date)
        .where(AgentWorkActivity.user_id == user.id)
        .order_by(AgentWorkActivity.usage_date)
    )
    return list(rows)


async def _seed(db: AsyncSession, user: User, ages: list[int]) -> None:
    for n, age in enumerate(ages):
        entry = await _entry(db, user, _today() - timedelta(days=age), f"awret-{n}")
        db.add(_activity(entry, None))
    await db.commit()


def test_the_cutoff_is_today_minus_the_retention_and_none_keeps_everything() -> None:
    today = date(2026, 12, 18)
    assert activity_cutoff(30, today=today) == date(2026, 11, 18)
    assert activity_cutoff(0, today=today) is None
    assert type(get_settings()).model_fields["agent_activity_retention_days"].default == 400


async def test_the_purge_deletes_rows_before_the_cutoff_in_batches(db_session: AsyncSession, agent: User) -> None:
    # Ages in days: 30 is the cutoff day itself, kept.
    await _seed(db_session, agent, [45, 40, 35, 31, 30, 1])

    with patch.object(db_session, "commit", wraps=db_session.commit) as commit:
        assert await purge_expired_activities(db_session, RETENTION, batch_size=2) == 4

    # 2 + 2 + 0: each batch its own transaction, the short one says nothing is left; then the audit row.
    assert commit.await_count == 4
    assert await _days_stored(db_session, agent) == [_today() - timedelta(days=30), _today() - timedelta(days=1)]


async def test_zero_retention_keeps_everything(db_session: AsyncSession, agent: User) -> None:
    await _seed(db_session, agent, [900, 1])
    assert await purge_expired_activities(db_session, 0) == 0
    assert len(await _days_stored(db_session, agent)) == 2


async def test_a_spent_time_budget_leaves_the_rest_to_the_next_run(db_session: AsyncSession, agent: User) -> None:
    await _seed(db_session, agent, [50, 49, 48, 47, 46])
    assert await purge_expired_activities(db_session, RETENTION, batch_size=2, time_budget=0) == 2
    assert await purge_expired_activities(db_session, RETENTION, batch_size=2, time_budget=0) == 2
    assert await purge_expired_activities(db_session, RETENTION, batch_size=2, time_budget=0) == 1
    assert await _days_stored(db_session, agent) == []


def _plan_nodes(node: dict) -> list[dict]:
    nodes = [node]
    for child in node.get("Plans", []):
        nodes.extend(_plan_nodes(child))
    return nodes


#: Rows the plan test gives the table: enough that the index beats a scan and a sort, as on a real instance.
PLAN_ROWS = 5000


async def _planner_sees_a_full_table(db: AsyncSession, user: User) -> None:
    """Store :data:`PLAN_ROWS` activities over many days and ANALYZE the table, in the test's transaction.

    Without this the plan follows whatever statistics the shared test database has: on a table
    other tests filled and emptied, an autovacuum's ANALYZE records it as (nearly) empty, and the
    planner then rightly prefers a scan and a sort. ANALYZE counts the transaction's own rows.
    """
    entry = await _entry(db, user, date(2024, 1, 1), "awret-plan")
    db.add_all(
        AgentWorkActivity(
            user_id=user.id,
            reporter_user_id=user.id,
            idempotency_key=f"awret-plan-{n}",
            usage_entry_id=entry.id,
            tool_slug=entry.tool_slug,
            external_session_id=entry.external_session_id,
            usage_date=date(2024, 1, 1) + timedelta(days=n // 10),
            level="counts",
            activity_version=1,
        )
        for n in range(PLAN_ROWS)
    )
    await db.flush()
    await db.execute(text("ANALYZE agent_work_activities"))


async def test_the_batch_is_the_oldest_rows_read_on_the_usage_date_index(db_session: AsyncSession, agent: User) -> None:
    # A generic plan (asyncpg's prepared statements) knows neither the cutoff nor the batch size.
    # The batch is fetched first (an InitPlan) in usage_date order, which the index gives without
    # a sort; the delete never joins the batch against the table.
    await _planner_sees_a_full_table(db_session, agent)
    stmt = purge_batch_statement(date(2026, 1, 1), 1000)
    sql = str(stmt.compile(dialect=db_session.get_bind().dialect, compile_kwargs={"render_postcompile": True}))
    await db_session.execute(
        text(
            "CREATE FUNCTION pg_temp.generic_plan(q text) RETURNS json LANGUAGE plpgsql AS $fn$"
            " DECLARE plan json; BEGIN"
            " EXECUTE 'EXPLAIN (GENERIC_PLAN, FORMAT JSON) ' || q INTO plan; RETURN plan;"
            " END $fn$"
        )
    )
    plan = (await db_session.execute(text("SELECT pg_temp.generic_plan(:q)"), {"q": sql})).scalar_one()
    nodes = _plan_nodes(plan[0]["Plan"])

    assert [n["Node Type"] for n in nodes if "Join Type" in n] == []
    assert any(n.get("Parent Relationship") == "InitPlan" for n in nodes)
    assert any(n.get("Index Name") == "ix_agent_work_activities_usage_date" for n in nodes), nodes
    assert not any(n["Node Type"] == "Sort" for n in nodes)


async def test_a_run_that_deletes_rows_is_audited_once(db_session: AsyncSession, agent: User) -> None:
    await _seed(db_session, agent, [45, 40, 1])
    assert await purge_expired_activities(db_session, RETENTION, batch_size=1) == 2
    assert await purge_expired_activities(db_session, RETENTION) == 0

    rows = (
        await db_session.scalars(select(SecurityAuditLog).where(SecurityAuditLog.event_type == "agent_activity_purged"))
    ).all()
    assert len(rows) == 1
    assert rows[0].user_id is None
    assert rows[0].details == {
        "cutoff": (_today() - timedelta(days=RETENTION)).isoformat(),
        "retention_days": RETENTION,
        "deleted": 2,
        "stopped_early": False,
    }


async def test_a_run_failing_after_deleting_rows_is_still_audited(
    db_session: AsyncSession, agent: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first batch is committed, the second fails: the audit row records the committed one, then it raises."""
    from sqlalchemy.sql import Delete

    await _seed(db_session, agent, [45, 40, 1])
    real_execute = db_session.execute
    deletes = 0

    async def execute(statement, *args, **kwargs):
        nonlocal deletes
        if isinstance(statement, Delete):
            deletes += 1
            if deletes == 2:
                raise RuntimeError("connection lost")
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", execute)
    with pytest.raises(RuntimeError, match="connection lost"):
        await purge_expired_activities(db_session, RETENTION, batch_size=1)
    monkeypatch.undo()

    rows = (
        await db_session.scalars(select(SecurityAuditLog).where(SecurityAuditLog.event_type == "agent_activity_purged"))
    ).all()
    assert [(r.details["deleted"], r.details["stopped_early"]) for r in rows] == [(1, True)]


def test_a_retention_under_30_days_other_than_0_is_refused() -> None:
    with pytest.raises(ValidationError, match="AGENT_ACTIVITY_RETENTION_DAYS"):
        Settings(secret_key="x" * 40, agent_activity_retention_days=29)
    for days in (0, 30):
        assert Settings(secret_key="x" * 40, agent_activity_retention_days=days).agent_activity_retention_days == days


async def _session_rows(db: AsyncSession, user: User, session_id: str) -> list[str | None]:
    rows = await db.scalars(
        select(AgentWorkSession.thread)
        .where(AgentWorkSession.user_id == user.id, AgentWorkSession.external_session_id == session_id)
        .execution_options(populate_existing=True)
    )
    return sorted(rows, key=lambda thread: thread or "")


async def _links(db: AsyncSession, user: User, session_id: str) -> set[tuple[str | None, int, int | None]]:
    rows = await db.execute(
        select(AgentWorkSession.thread, AgentWorkSessionIssue.project_id, AgentWorkSessionIssue.issue_id)
        .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionIssue.work_session_id)
        .where(AgentWorkSession.user_id == user.id, AgentWorkSession.external_session_id == session_id)
        .execution_options(populate_existing=True)
    )
    return {tuple(row) for row in rows.all()}  # type: ignore[misc]


async def _project(db: AsyncSession, key: str) -> Project:
    project: Project = ProjectFactory.build(key=key, name=f"Retention {key}")
    db.add(project)
    await db.flush()
    return project


async def _built_session(
    db: AsyncSession, user: User, session_id: str, age: int, project: Project | None = None
) -> AiUsageEntry:
    """A client session dated *age* days ago, a main thread and one subagent, with its rows built."""
    entry = await _entry(db, user, _today() - timedelta(days=age), session_id)
    entry.project_id = project.id if project is not None else None
    db.add_all([_activity(entry, "main-hash"), _activity(entry, "sub-1", kind="subagent")])
    await db.flush()
    await AgentWorkSessionService().rebuild(db, user.id, session_id)
    await db.commit()
    assert await _session_rows(db, user, session_id) == [None, "sub-1"]
    return entry


async def _purge_and_rebuild(db: AsyncSession, user: User, session_id: str) -> None:
    with patch.object(get_settings(), "agent_activity_retention_days", RETENTION):
        await purge_expired_activities(db, RETENTION)
        await AgentWorkSessionService().rebuild(db, user.id, session_id)
        await db.commit()


async def test_after_the_purge_a_rebuild_keeps_the_session_from_its_entries(
    db_session: AsyncSession, agent: User
) -> None:
    await _built_session(db_session, agent, "awret-old", age=45)
    await _purge_and_rebuild(db_session, agent, "awret-old")
    # The main row stays (the usage entry names it); the subagent row went with its activity.
    assert await _session_rows(db_session, agent, "awret-old") == [None]


async def test_an_old_session_without_rows_is_built(db_session: AsyncSession, agent: User) -> None:
    # Imported or manual usage, or a reporter without activity: never any activity row.
    await _entry(db_session, agent, _today() - timedelta(days=200), "awret-imported")
    await db_session.commit()
    await _purge_and_rebuild(db_session, agent, "awret-imported")
    assert await _session_rows(db_session, agent, "awret-imported") == [None]


async def test_an_old_entry_moved_to_another_project_moves_the_sessions_links(
    db_session: AsyncSession, agent: User
) -> None:
    secret, other = await _project(db_session, "AWRETS"), await _project(db_session, "AWRETO")
    entry = await _built_session(db_session, agent, "awret-moved", age=45, project=secret)
    await _purge_and_rebuild(db_session, agent, "awret-moved")

    entry.project_id = other.id
    await db_session.flush()
    await AgentWorkSessionService().rebuild(db_session, agent.id, "awret-moved")
    await db_session.commit()

    links = await _links(db_session, agent, "awret-moved")
    assert links == {(None, other.id, None)}
    # The confidential project no longer sees the session at all.
    assert not any(project_id == secret.id for _thread, project_id, _issue in links)


async def test_an_old_entry_excluded_or_deleted_is_followed(db_session: AsyncSession, agent: User) -> None:
    project = await _project(db_session, "AWRETX")
    entry = await _built_session(db_session, agent, "awret-gone", age=45, project=project)
    await _purge_and_rebuild(db_session, agent, "awret-gone")

    # Excluding from reports changes no source of the session: it is rebuilt and stays.
    entry.excluded_at = utcnow()
    await db_session.flush()
    await AgentWorkSessionService().rebuild(db_session, agent.id, "awret-gone")
    await db_session.commit()
    assert await _links(db_session, agent, "awret-gone") == {(None, project.id, None)}

    await db_session.delete(entry)
    await db_session.flush()
    assert await AgentWorkSessionService().rebuild(db_session, agent.id, "awret-gone") is None
    await db_session.commit()
    assert await _session_rows(db_session, agent, "awret-gone") == []


async def test_an_old_session_written_by_an_older_projection_is_brought_up_to_date(
    db_session: AsyncSession, agent: User
) -> None:
    await _built_session(db_session, agent, "awret-stale", age=45)
    await _purge_and_rebuild(db_session, agent, "awret-stale")
    await db_session.execute(
        update(AgentWorkSession)
        .where(AgentWorkSession.user_id == agent.id, AgentWorkSession.external_session_id == "awret-stale")
        .values(projection_version=0)
    )
    await db_session.commit()

    await AgentWorkSessionService().rebuild(db_session, agent.id, "awret-stale")
    await db_session.commit()
    versions = await db_session.scalars(
        select(AgentWorkSession.projection_version)
        .where(AgentWorkSession.user_id == agent.id, AgentWorkSession.external_session_id == "awret-stale")
        .execution_options(populate_existing=True)
    )
    assert list(versions) == [PROJECTION_VERSION]


async def test_a_session_spanning_the_cutoff_keeps_what_is_still_kept(db_session: AsyncSession, agent: User) -> None:
    old = await _entry(db_session, agent, _today() - timedelta(days=45), "awret-span")
    new = await _entry(db_session, agent, _today() - timedelta(days=2), "awret-span")
    db_session.add_all(
        [
            _activity(old, "main-hash"),
            _activity(old, "sub-old", kind="subagent"),
            _activity(new, "main-hash"),
            _activity(new, "sub-new", kind="subagent"),
        ]
    )
    await db_session.flush()
    await AgentWorkSessionService().rebuild(db_session, agent.id, "awret-span")
    await db_session.commit()
    assert await _session_rows(db_session, agent, "awret-span") == [None, "sub-new", "sub-old"]

    await _purge_and_rebuild(db_session, agent, "awret-span")

    assert await _session_rows(db_session, agent, "awret-span") == [None, "sub-new"]
    main = await db_session.scalar(
        select(AgentWorkSession)
        .where(AgentWorkSession.external_session_id == "awret-span", AgentWorkSession.thread.is_(None))
        .execution_options(populate_existing=True)
    )
    # The main row still spans both days: the old entry is kept.
    assert main is not None and main.started_at == old.started_at


async def test_a_recent_session_is_not_touched_by_the_purge(db_session: AsyncSession, agent: User) -> None:
    await _built_session(db_session, agent, "awret-new", age=2)
    with patch.object(get_settings(), "agent_activity_retention_days", RETENTION):
        assert await purge_expired_activities(db_session, RETENTION) == 0
    assert await _session_rows(db_session, agent, "awret-new") == [None, "sub-1"]
