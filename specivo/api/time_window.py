"""The ``since`` / ``until`` / ``as_of`` query parameters of every REST read that takes a time window.

A route adds ``window: TimeWindow = TIME_WINDOW`` (or ``TIME_RANGE`` where
a point in time makes no sense) and gets the parsed
:class:`~specivo.core.time_window.TimeWindow`: dates read in the caller's
time zone, 422 with the field named for a malformed value, a reversed
window, or ``as_of`` combined with the others. The parameter descriptions
are :data:`~specivo.core.time_window.WINDOW_DOCS`, the same text the MCP
tools show.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Query

from specivo.core.security import get_current_user
from specivo.core.time_window import AS_OF, MAX_BOUND_CHARS, SINCE, UNTIL, WINDOW_DOCS, TimeWindow, parse_window
from specivo.models.user import User


def _bound(name: str) -> Any:
    return Query(None, max_length=MAX_BOUND_CHARS, description=WINDOW_DOCS[name])


async def time_window_params(
    since: str | None = _bound(SINCE),
    until: str | None = _bound(UNTIL),
    as_of: str | None = _bound(AS_OF),
    current_user: User = Depends(get_current_user),
) -> TimeWindow:
    """``since``, ``until`` and ``as_of``, parsed in the caller's time zone."""
    return parse_window(since, until, as_of, tz=current_user.timezone)


async def time_range_params(
    since: str | None = _bound(SINCE),
    until: str | None = _bound(UNTIL),
    current_user: User = Depends(get_current_user),
) -> TimeWindow:
    """``since`` and ``until`` only (no point in time), parsed in the caller's time zone."""
    return parse_window(since, until, tz=current_user.timezone)


TIME_WINDOW = Depends(time_window_params)
TIME_RANGE = Depends(time_range_params)
