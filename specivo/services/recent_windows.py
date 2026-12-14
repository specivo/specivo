"""Read the newest rows of a feed window by window, so a time index stops early.

A feed ordered by time with a ``LIMIT`` (the dashboard activity) is read with
an extra ``ts >= now - window`` for growing windows; the first window that
holds a full page answers. Rows newer than the window bound come before every
row outside it, so the page is exactly the one the unbounded query returns;
the bound only lets Postgres stop walking the time index (or pick a project
index) early when the reader sees little of a large instance.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow


async def newest_in_windows(
    session: AsyncSession, stmt: Any, ts_column: Any, limit: int, windows: Sequence[timedelta | None]
) -> list[Any]:
    """*stmt*'s first *limit* scalars, read under each window in turn until one holds *limit* rows (None: no bound).

    *stmt* is ordered newest first by *ts_column* and carries no ``LIMIT``: this applies *limit* itself, so the
    page size and the "window is full" test cannot disagree.
    """
    now = utcnow()
    rows: list[Any] = []
    for window in windows:
        windowed = (stmt if window is None else stmt.where(ts_column >= now - window)).limit(limit)
        rows = list((await session.execute(windowed)).scalars().all())
        if len(rows) >= limit:
            break
    return rows
