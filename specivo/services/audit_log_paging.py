"""Paging of the security audit log: the default time range and the capped count.

The audit log grows by a row on nearly every request, so its listings
(``/admin/audit-log/``, ``GET /api/v1/admin/audit-logs/``) never read or count
all of it unasked:

- :func:`default_start`: without a start of the range they read the last
  :data:`~specivo.core.constants.AUDIT_LOG_DEFAULT_DAYS` days before its end.
- :func:`capped_page`: the count stops one row past
  ``max(AUDIT_LOG_COUNT_CAP, offset + limit)``, as keyword search's does. An
  exact count over every partition costs seconds on a large instance, and a
  page past the cap still learns that a next page exists.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.models.security_audit import SecurityAuditLog


@dataclass(frozen=True, slots=True)
class AuditPage:
    """One page of audit rows and how many rows match.

    When more rows match than were counted, ``total`` is the count limit and
    ``total_is_lower_bound`` is true (shown ``1000+``).
    """

    items: list[SecurityAuditLog]
    total: int
    total_is_lower_bound: bool = False


def default_start(before: datetime | None) -> datetime:
    """The start of the default range: ``AUDIT_LOG_DEFAULT_DAYS`` days before *before*, or before now."""
    return (before or datetime.now(UTC)) - timedelta(days=constants.AUDIT_LOG_DEFAULT_DAYS)


async def capped_page(
    session: AsyncSession,
    items: list[SecurityAuditLog],
    conditions: Sequence[ColumnElement[bool]],
    *,
    offset: int,
    limit: int,
) -> AuditPage:
    """*items* with the count of the rows matching *conditions*, stopped one past the count limit."""
    count_limit = max(constants.AUDIT_LOG_COUNT_CAP, offset + limit)
    counted = select(SecurityAuditLog.id).where(*conditions).limit(count_limit + 1).subquery()
    total = (await session.execute(select(func.count()).select_from(counted))).scalar_one()
    if total > count_limit:
        return AuditPage(items, count_limit, total_is_lower_bound=True)
    return AuditPage(items, total)
