"""AI usage month names, bounds and their health check."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from specivo.core import partitioning
from specivo.core.partitioning import MonthTable, SiblingGroup

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _bounds(month: date) -> tuple[str, str]:
    return month.isoformat(), partitioning._add_months(month, 1).isoformat()


AI_USAGE = SiblingGroup(
    key="ai_usage_entries",
    tables=(
        MonthTable(
            parent="ai_usage_entries",
            key="usage_date",
            default="ai_usage_entries_default",
            name=lambda month: f"ai_usage_entries_{month.year:04d}_{month.month:02d}",
            bounds=_bounds,
            reinsert_into_child=True,
        ),
    ),
    month_of_key=(
        "CASE WHEN {key} BETWEEN DATE '0001-01-01' AND DATE '9999-11-30' THEN date_trunc('month', {key})::date END"
    ),
)


async def ready(session: AsyncSession, *, today: date | None = None) -> bool:
    """Whether the current and next month's partitions are present, without reading usage rows."""
    current = (today or datetime.now(UTC).date()).replace(day=1)
    following = partitioning._add_months(current, 1)
    table = AI_USAGE.tables[0]
    return not await partitioning.missing(session, (table.default, table.name(current), table.name(following)))
