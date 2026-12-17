"""Paging of the security audit log: the default time range and the capped count.

The audit log grows by a row on nearly every request, so its listings
(``/admin/audit-log/``, ``GET /api/v1/admin/audit-logs/``) never read or count
all of it unasked:

- :func:`effective_start`: without a start of the range they read the last
  :data:`~specivo.core.constants.AUDIT_LOG_DEFAULT_DAYS` days before its end
  (the API reads the whole history when it is asked about a person or an
  address, or for ``all_time``).
- :func:`capped_page`: the count stops one row past
  ``max(AUDIT_LOG_COUNT_CAP, offset + limit)``, as keyword search's does. An
  exact count over every partition costs seconds on a large instance, and a
  page past the cap still learns that a next page exists.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.models.security_audit import SecurityAuditLog


@dataclass(frozen=True, slots=True)
class AuditPage:
    """One page of audit rows and how many rows match.

    When more rows match than were counted, ``total`` is one past the count
    limit (the rows counted) and ``total_is_lower_bound`` is true: the page
    shows ``1000+``, and a reader paging ``while offset < total`` reaches the
    next page.
    """

    items: list[SecurityAuditLog]
    total: int
    total_is_lower_bound: bool = False

    def has_more(self, offset: int) -> bool:
        """Whether rows follow this page."""
        return offset + len(self.items) < self.total


def effective_start(
    after: datetime | None, before: datetime | None, *, all_time: bool = False, identities: Sequence[object] = ()
) -> datetime | None:
    """The start of the range read: *after* when given, else the default range, ``AUDIT_LOG_DEFAULT_DAYS`` days
    before *before* (or before now).

    No default start (the whole history) with *all_time*, or when any of
    *identities* (a user or an address the query names) is given: an
    investigation of a person or an address wants every event.
    """
    if after is not None or all_time or any(value is not None for value in identities):
        return after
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
    return AuditPage(items, total, total_is_lower_bound=total > count_limit)


def page_statement(conditions: Sequence[ColumnElement[bool]], *, offset: int, limit: int) -> Select:
    """The rows matching *conditions*, newest first (``ix_security_audit_created_at_id``'s order)."""
    return (
        select(SecurityAuditLog)
        .where(*conditions)
        .order_by(SecurityAuditLog.created_at.desc(), SecurityAuditLog.id.desc())
        .offset(offset)
        .limit(limit)
    )
