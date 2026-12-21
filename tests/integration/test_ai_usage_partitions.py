"""AI usage keeps global identity through monthly partition changes."""

from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import partitioning
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.tasks.partition_management import AI_USAGE
from tests.factories.user import UserFactory

# Serial: splitting the default partition takes ACCESS EXCLUSIVE on it (and SHARE ROW EXCLUSIVE on the
# tables the group locks first), which waits for the open transaction of any other worker writing usage
# entries; the step gives up at its lock_timeout, ``ensure`` returns [] and the test fails under -n 2.
pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_INSERT = text(
    "INSERT INTO ai_usage_entries (user_id, reporter_user_id, source, tool_slug, model,"
    " usage_date, input, idempotency_key, cost_type, cost_basis, priced_at)"
    " VALUES (:user_id, :user_id, 'manual', 'claude-code', 'Partition check',"
    " :day, 10, 'partition-check', 'free', 'unpriced', now()) RETURNING id"
)


async def _location(session: AsyncSession, entry_id: int) -> str:
    return str(
        await session.scalar(
            text("SELECT tableoid::regclass::text FROM ai_usage_entries WHERE id = :id"), {"id": entry_id}
        )
    )


async def _counted(session: AsyncSession, user_id: int) -> int:
    return int(
        await session.scalar(
            text("SELECT coalesce(sum(entries), 0) FROM ai_usage_daily_delta WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
        or 0
    )


async def test_default_split_keeps_usage_keys_and_deltas(db_session: AsyncSession) -> None:
    user = UserFactory.build()
    db_session.add(user)
    await db_session.flush()
    day = date(2021, 6, 8)
    entry_id = await db_session.scalar(_INSERT, {"user_id": user.id, "day": day})
    assert entry_id is not None
    assert await _location(db_session, entry_id) == "ai_usage_entries_default"
    assert await _counted(db_session, user.id) == 1

    assert await partitioning.ensure(db_session, AI_USAGE, [date(2021, 6, 1)]) == ["ai_usage_entries_2021_06"]
    assert await _location(db_session, entry_id) == "ai_usage_entries_2021_06"
    assert await _counted(db_session, user.id) == 1

    with pytest.raises(IntegrityError, match="uq_ai_usage_entry_keys_user_key"):
        async with db_session.begin_nested():
            await db_session.execute(_INSERT, {"user_id": user.id, "day": date(2021, 7, 8)})

    entry = await db_session.get(AiUsageEntry, entry_id)
    assert entry is not None
    entry.usage_date = date(2021, 7, 8)
    await db_session.flush()
    assert await _location(db_session, entry_id) == "ai_usage_entries_default"
    assert await _counted(db_session, user.id) == 1

    await db_session.delete(entry)
    await db_session.flush()
    assert await _counted(db_session, user.id) == 0
    assert await db_session.scalar(_INSERT, {"user_id": user.id, "day": day}) != entry_id
