"""Agent sessions backfill at scale: 5,000 synthetic client sessions, each with a subagent thread.

Serial: it measures time. The rate it prints is the figure the backfill's run
time estimate rests on.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import AgentWorkSession
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.services.agent_work_session_backfill import backfill
from tests.factories.user import ServiceAccountFactory

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.service,
    pytest.mark.serial,
    pytest.mark.slow,
]

SESSIONS = int(__import__("os").environ.get("AWBFS_SESSIONS", "5000"))
DAY = date(2026, 11, 20)
T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
#: Generous: well under the CI time limit of the serial pass, and far above the measured time.
MAX_SECONDS = 300


def _factory(session: AsyncSession) -> Any:
    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        yield session

    return _session


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def test_five_thousand_client_sessions(db_session: AsyncSession, capsys: pytest.CaptureFixture[str]) -> None:
    agent = ServiceAccountFactory.build(login="awbfs_agent", status="active")
    db_session.add(agent)
    await db_session.flush()
    entry_rows = [
        {
            "user_id": agent.id,
            "reporter_user_id": agent.id,
            "source": "manual",
            "attribution_method": "explicit",
            "tool_slug": "claude-code",
            "provider": "testlab",
            "model": "lab-model-1",
            "usage_date": DAY,
            "started_at": T0 + timedelta(seconds=n),
            "ended_at": T0 + timedelta(seconds=n + 60),
            "request_count": 1,
            "input": 1000,
            "output": 100,
            "cost_type": "api",
            "priced_at": T0,
            "marginal_amount": Decimal("0.10"),
            "marginal_currency": "USD",
            "api_equivalent_amount": Decimal("0.10"),
            "api_equivalent_currency": "USD",
            "cost_basis": "calculated",
            "external_session_id": f"awbfs-{n:05d}",
        }
        for n in range(SESSIONS)
    ]
    ids: list[int] = []
    for start in range(0, SESSIONS, 1000):
        result = await db_session.execute(
            insert(AiUsageEntry).values(entry_rows[start : start + 1000]).returning(AiUsageEntry.id)
        )
        ids.extend(result.scalars().all())
    span = [[_iso(T0), _iso(T0 + timedelta(minutes=1)), "edit"]]
    activity_rows = [
        {
            "user_id": agent.id,
            "reporter_user_id": agent.id,
            "idempotency_key": hashlib.sha256(f"awbfs|{entry_id}".encode()).hexdigest(),
            "usage_entry_id": entry_id,
            "tool_slug": "claude-code",
            "external_session_id": f"awbfs-{n:05d}",
            "thread": "sub",
            "thread_kind": "subagent",
            "usage_date": DAY,
            "level": "counts",
            "activity_version": 1,
            "categories": {"edit": {"count": 1, "seconds": 60}},
            "timeline": span,
            "details": {},
            "files_changed": 1,
        }
        for n, entry_id in enumerate(ids)
    ]
    for start in range(0, SESSIONS, 1000):
        await db_session.execute(insert(AgentWorkActivity).values(activity_rows[start : start + 1000]))
    await db_session.commit()
    agent_id = agent.id

    began = time.monotonic()
    counts = await backfill(_factory(db_session), apply=True)
    seconds = time.monotonic() - began

    assert counts.finished and counts.failed == 0 and counts.sessions == SESSIONS
    rows = await db_session.scalar(
        select(func.count()).select_from(AgentWorkSession).where(AgentWorkSession.user_id == agent_id)
    )
    assert rows == 2 * SESSIONS
    assert seconds < MAX_SECONDS
    with capsys.disabled():
        print(f"\nbackfill: {SESSIONS} client sessions in {seconds:.1f}s ({SESSIONS / seconds:.0f}/s)")
