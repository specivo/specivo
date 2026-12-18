"""The AI usage summary card on the admin dashboard: pending changes, the oldest one's age, and a stale warning.

Runs in the test's rolled-back transaction: the delta log is emptied first,
then one entry is written (its trigger appends one delta) and aged by hand.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.ai_usage_daily import ai_usage_daily_delta
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.services.ai_usage_rollup import STALE_AFTER, rollup_status
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _one_pending_delta(db: AsyncSession) -> None:
    await db.execute(delete(ai_usage_daily_delta))
    user = UserFactory.build(login="rs_user", status="active")
    db.add(user)
    await db.flush()
    db.add(
        AiUsageEntry(
            user_id=user.id,
            reporter_user_id=user.id,
            source="manual",
            tool_slug="claude-code",
            model="lab-model-1",
            usage_date=date(2026, 6, 1),
            input=10,
            cost_type="api",
            priced_at=datetime(2026, 6, 1, tzinfo=UTC),
            cost_basis="unpriced",
        )
    )
    await db.flush()


async def _dashboard(client: AsyncClient) -> str:
    response = await client.get("/admin/", cookies={"access_token": client.state.token})
    assert response.status_code == 200
    return response.text


async def test_status_counts_the_pending_deltas_and_their_age(db_session: AsyncSession) -> None:
    await _one_pending_delta(db_session)
    status = await rollup_status(db_session)
    assert status is not None
    assert status.pending == 1
    assert status.oldest is not None
    now = utcnow()
    assert not status.stale(now)
    assert status.stale(now + STALE_AFTER + timedelta(minutes=1))


async def test_the_dashboard_shows_the_card_and_warns_when_the_compactor_stopped(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await _one_pending_delta(db_session)
    page = await _dashboard(admin_client)
    assert 'data-testid="admin-usage-rollup-card"' in page
    assert "1 change waiting" in page
    assert 'data-testid="admin-usage-rollup-stale"' not in page

    await db_session.execute(update(ai_usage_daily_delta).values(created_at=utcnow() - timedelta(minutes=40)))
    await db_session.flush()
    page = await _dashboard(admin_client)
    assert 'data-testid="admin-usage-rollup-stale"' in page
    assert "Oldest: 40 min" in page
