"""Agenda API: what is scheduled between two dates for you, a project or a person, with overdue and at-risk markers.

``GET /api/v1/agenda/?since=&until=&scope=&kinds=`` answers
:meth:`specivo.services.calendar_service.CalendarService.items` as JSON:

- ``since`` / ``until``: the shared time window (an ISO date or date-time,
  read in your time zone; ``until`` is exclusive, so a date means up to the
  end of that day). Default: today and the next seven days. At most 366 days;
  422 beyond, or for a reversed window.
- ``scope``: ``me`` (default), ``project:KEY`` or ``user:<login>``. A project
  or person that does not exist and one you may not see answer the same 404.
- ``kinds``: repeated or comma-separated: ``issue_due``, ``issue_start``,
  ``issue_span``, ``version``, ``sprint``, ``recurring``, ``meeting``
  (default: all but ``issue_span``). 422 for another. Meetings are timed:
  ``start`` and ``end`` are instants, ``timezone`` the zone they were planned
  in; an occurrence of a meeting series that has no meeting yet has no
  ``ref`` and carries ``series_id``.

At most 2,000 items (``truncated``) and 200 overdue issues before the window
(``overdue_truncated``). Read-only.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from specivo.api.time_window import TIME_RANGE
from specivo.core.database import DbSession
from specivo.core.security import get_current_user
from specivo.core.time_window import TimeWindow
from specivo.models.user import User
from specivo.schemas.calendar import AgendaOut
from specivo.services.calendar_model import MAX_SCOPE_CHARS
from specivo.services.calendar_service import CalendarService

router = APIRouter(prefix="/agenda", tags=["calendar"])
_calendar = CalendarService()


@router.get("/", response_model=AgendaOut)
async def agenda(
    db: DbSession,
    window: TimeWindow = TIME_RANGE,
    scope: str = Query("me", max_length=MAX_SCOPE_CHARS, description="me, project:KEY or user:<login>"),
    kinds: list[str] | None = Query(
        None,
        max_length=20,
        description=(
            "issue_due, issue_start, issue_span, version, sprint, recurring, meeting (default: all but issue_span)"
        ),
    ),
    current_user: User = Depends(get_current_user),
) -> AgendaOut:
    """The scheduled items you may see in the window, by day, with markers; see the module docstring."""
    result = await _calendar.items(db, current_user, scope, window, kinds)
    return AgendaOut.model_validate(result.as_dict())
