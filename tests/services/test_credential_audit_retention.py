"""Credential audit retention: the cutoff in whole months, the batched purge, its audit row and its plan.

Dates are explicit: the purge is given the day it runs on, never the clock.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.credential import CredentialAuditLog, ExternalSystem
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.credential_audit_retention import (
    credential_audit_cutoff,
    purge_batch_statement,
    purge_expired_credential_audit,
)
from tests.factories.user import ServiceAccountFactory

pytestmark = [pytest.mark.service]

TODAY = date(2026, 12, 18)
#: With 24 months on 18 December 2026, the first moment kept is 1 December 2024, midnight UTC.
CUTOFF = datetime(2024, 12, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def owner(db_session: AsyncSession) -> tuple[ExternalSystem, User]:
    agent: User = ServiceAccountFactory.build(login="cret_agent", status="active")
    system = ExternalSystem(system_type="github", name="cret-github", config={"org": "example"})
    db_session.add_all([agent, system])
    await db_session.commit()
    return system, agent


async def _seed(db: AsyncSession, owner: tuple[ExternalSystem, User], *moments: datetime) -> None:
    system, agent = owner
    for n, moment in enumerate(moments):
        db.add(
            CredentialAuditLog(
                system_id=system.id,
                system_name=system.name,
                agent_user_id=agent.id,
                agent_login=agent.login,
                action="issued",
                details={"n": n},
                created_at=moment,
            )
        )
    await db.commit()


async def _kept(db: AsyncSession, owner: tuple[ExternalSystem, User]) -> list[datetime]:
    rows = await db.scalars(
        select(CredentialAuditLog.created_at)
        .where(CredentialAuditLog.agent_user_id == owner[1].id)
        .order_by(CredentialAuditLog.created_at)
    )
    return list(rows)


def test_the_cutoff_keeps_whole_months_and_zero_keeps_everything() -> None:
    assert credential_audit_cutoff(24, today=TODAY) == CUTOFF
    assert credential_audit_cutoff(1, today=TODAY) == datetime(2026, 11, 1, tzinfo=UTC)
    assert credential_audit_cutoff(12, today=date(2026, 1, 1)) == datetime(2025, 1, 1, tzinfo=UTC)
    assert credential_audit_cutoff(0, today=TODAY) is None
    assert type(get_settings()).model_fields["credential_audit_retention_months"].default == 24


async def test_rows_older_than_the_retention_go_and_the_rest_stay(db_session: AsyncSession, owner) -> None:
    old = datetime(2024, 11, 30, 23, 59, 59, tzinfo=UTC)
    older = datetime(2023, 5, 2, 8, 0, tzinfo=UTC)
    recent = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    await _seed(db_session, owner, older, old, CUTOFF, recent)

    # Not before: a month earlier the cutoff is 1 November 2024; only the 2023 row is old enough then.
    assert await purge_expired_credential_audit(db_session, 24, today=date(2026, 11, 30)) == 1
    assert await _kept(db_session, owner) == [old, CUTOFF, recent]

    assert await purge_expired_credential_audit(db_session, 24, today=TODAY, batch_size=1) == 1
    assert await _kept(db_session, owner) == [CUTOFF, recent]


async def test_zero_keeps_everything(db_session: AsyncSession, owner) -> None:
    await _seed(db_session, owner, datetime(2001, 1, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
    assert await purge_expired_credential_audit(db_session, 0, today=TODAY) == 0
    assert len(await _kept(db_session, owner)) == 2


async def test_a_spent_time_budget_leaves_the_rest_to_the_next_run(db_session: AsyncSession, owner) -> None:
    await _seed(db_session, owner, *(datetime(2020, month, 1, tzinfo=UTC) for month in range(1, 6)))
    for expected in (2, 2, 1):
        deleted = await purge_expired_credential_audit(db_session, 24, today=TODAY, batch_size=2, time_budget=0)
        assert deleted == expected
    assert await _kept(db_session, owner) == []


async def test_a_run_that_deletes_rows_is_audited_once(db_session: AsyncSession, owner) -> None:
    await _seed(db_session, owner, datetime(2022, 3, 4, tzinfo=UTC), datetime(2022, 3, 5, tzinfo=UTC))
    assert await purge_expired_credential_audit(db_session, 24, today=TODAY, batch_size=1) == 2
    assert await purge_expired_credential_audit(db_session, 24, today=TODAY) == 0

    rows = (
        await db_session.scalars(
            select(SecurityAuditLog).where(SecurityAuditLog.event_type == "credential_audit_purged")
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].user_id is None
    assert rows[0].resource_type == "credential_audit_log"
    assert rows[0].details == {
        "cutoff": "2024-12-01",
        "retention_months": 24,
        "deleted": 2,
        "stopped_early": False,
    }


def _plan_nodes(node: dict) -> list[dict]:
    nodes = [node]
    for child in node.get("Plans", []):
        nodes.extend(_plan_nodes(child))
    return nodes


#: Rows the plan test gives the table: enough that the index beats a scan and a sort, as on a real instance.
PLAN_ROWS = 5000


async def test_the_batch_is_the_oldest_rows_read_on_the_created_at_index(db_session: AsyncSession, owner) -> None:
    # A generic plan (asyncpg's prepared statements) knows neither the cutoff nor the batch size, and no
    # planner setting is changed: the batch is fetched first (an InitPlan) in created_at order, which
    # the index gives without a sort, and the delete never joins the batch against the table.
    # The table gets rows and fresh statistics first (ANALYZE counts the transaction's own rows): on
    # the shared test database it may be recorded as empty, and an empty table is rightly scanned.
    await _seed(db_session, owner, *(datetime(2020, 1, 1, tzinfo=UTC) + timedelta(hours=n) for n in range(PLAN_ROWS)))
    await db_session.execute(text("ANALYZE credential_audit_logs"))
    stmt = purge_batch_statement(CUTOFF, 1000)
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
    assert any(n.get("Index Name") == "ix_credential_audit_logs_created_at" for n in nodes), nodes
    assert not any(n["Node Type"] == "Sort" for n in nodes)


async def test_a_run_failing_after_deleting_rows_is_still_audited(
    db_session: AsyncSession, owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first batch is committed, the second fails: the audit row records the committed one, then it raises."""
    from sqlalchemy.sql import Delete

    await _seed(db_session, owner, datetime(2023, 1, 1, tzinfo=UTC), datetime(2023, 2, 1, tzinfo=UTC))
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
        await purge_expired_credential_audit(db_session, 24, today=TODAY, batch_size=1)
    monkeypatch.undo()

    assert await _kept(db_session, owner) == [datetime(2023, 2, 1, tzinfo=UTC)]
    rows = (
        await db_session.scalars(
            select(SecurityAuditLog).where(SecurityAuditLog.event_type == "credential_audit_purged")
        )
    ).all()
    assert [r.details["deleted"] for r in rows] == [1]
    assert rows[0].details["stopped_early"] is True
