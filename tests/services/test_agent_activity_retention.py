"""Agent work activity retention: the cutoff, the batched purge, and the read model rows a purge leaves alone.

The purge deletes rows dated before the cutoff (today minus
``AGENT_ACTIVITY_RETENTION_DAYS``), batch by batch, and nothing with ``0``.
A client session whose usage all lies before the cutoff is settled: once its
activity is gone a rebuild keeps its agent session rows as they were built,
where a rebuild with the activity kept forever drops the subagent row.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import AgentWorkSession
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.user import User
from specivo.services.agent_activity_retention import (
    activity_cutoff,
    is_settled,
    purge_batch_statement,
    purge_expired_activities,
)
from specivo.services.agent_work_session_service import AgentWorkSessionService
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


def test_a_session_is_settled_when_every_entry_is_before_the_cutoff() -> None:
    cutoff = date(2026, 11, 18)
    assert is_settled([date(2026, 11, 1), date(2026, 11, 17)], cutoff)
    assert not is_settled([date(2026, 11, 1), date(2026, 11, 18)], cutoff)
    assert not is_settled([], cutoff)
    assert not is_settled([None], cutoff)
    with patch.object(get_settings(), "agent_activity_retention_days", 0):
        assert not is_settled([date(2000, 1, 1)])


async def test_the_purge_deletes_rows_before_the_cutoff_in_batches(db_session: AsyncSession, agent: User) -> None:
    # Ages in days: 30 is the cutoff day itself, kept.
    await _seed(db_session, agent, [45, 40, 35, 31, 30, 1])

    with patch.object(db_session, "commit", wraps=db_session.commit) as commit:
        assert await purge_expired_activities(db_session, RETENTION, batch_size=2) == 4

    # 2 + 2 + 0: each batch its own transaction, the short one says nothing is left.
    assert commit.await_count == 3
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


async def test_the_batch_is_read_on_the_usage_date_index(db_session: AsyncSession) -> None:
    # A generic plan (as asyncpg's prepared statements get) with sequential scans priced out:
    # the batch must have an index to read, the one migration 0154 added.
    stmt = purge_batch_statement(date(2026, 1, 1), 1000)
    sql = str(stmt.compile(dialect=db_session.get_bind().dialect, compile_kwargs={"render_postcompile": True}))
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    await db_session.execute(
        text(
            "CREATE FUNCTION pg_temp.generic_plan(q text) RETURNS text LANGUAGE plpgsql AS $fn$"
            " DECLARE line text; plan text := ''; BEGIN"
            " FOR line IN EXECUTE 'EXPLAIN (GENERIC_PLAN) ' || q LOOP plan := plan || line || chr(10); END LOOP;"
            " RETURN plan; END $fn$"
        )
    )
    plan = (await db_session.execute(text("SELECT pg_temp.generic_plan(:q)"), {"q": sql})).scalar_one()
    assert "ix_agent_work_activities_usage_date" in plan, plan


async def _session_rows(db: AsyncSession, user: User, session_id: str) -> list[str | None]:
    rows = await db.scalars(
        select(AgentWorkSession.thread)
        .where(AgentWorkSession.user_id == user.id, AgentWorkSession.external_session_id == session_id)
        .execution_options(populate_existing=True)
    )
    return sorted(rows, key=lambda thread: thread or "")


async def _built_session(db: AsyncSession, user: User, session_id: str, age: int) -> None:
    """A client session dated *age* days ago, a main thread and one subagent, with its rows built."""
    entry = await _entry(db, user, _today() - timedelta(days=age), session_id)
    db.add_all([_activity(entry, "main-hash"), _activity(entry, "sub-1", kind="subagent")])
    await db.flush()
    await AgentWorkSessionService().rebuild(db, user.id, session_id)
    await db.commit()
    assert await _session_rows(db, user, session_id) == [None, "sub-1"]


async def test_a_settled_session_keeps_its_rows_after_its_activity_is_purged(
    db_session: AsyncSession, agent: User
) -> None:
    await _built_session(db_session, agent, "awret-old", age=45)
    with patch.object(get_settings(), "agent_activity_retention_days", RETENTION):
        assert await purge_expired_activities(db_session, RETENTION) == 2
        await AgentWorkSessionService().rebuild(db_session, agent.id, "awret-old")
        await db_session.commit()
    assert await _session_rows(db_session, agent, "awret-old") == [None, "sub-1"]


async def test_without_retention_a_rebuild_follows_the_activity_that_is_left(
    db_session: AsyncSession, agent: User
) -> None:
    # The contrast: what the guard prevents. With activity kept forever nothing is settled.
    await _built_session(db_session, agent, "awret-kept", age=45)
    with patch.object(get_settings(), "agent_activity_retention_days", 0):
        await db_session.execute(delete(AgentWorkActivity).where(AgentWorkActivity.external_session_id == "awret-kept"))
        await AgentWorkSessionService().rebuild(db_session, agent.id, "awret-kept")
        await db_session.commit()
    assert "sub-1" not in await _session_rows(db_session, agent, "awret-kept")


async def test_a_recent_session_is_rebuilt_as_usual(db_session: AsyncSession, agent: User) -> None:
    await _built_session(db_session, agent, "awret-new", age=2)
    with patch.object(get_settings(), "agent_activity_retention_days", RETENTION):
        assert await purge_expired_activities(db_session, RETENTION) == 0
    assert await _session_rows(db_session, agent, "awret-new") == [None, "sub-1"]
