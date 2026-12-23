"""Timeline API: what a project's timeline (Gantt) draws, filtered for you.

``GET /api/v1/projects/{key}/timeline/?since=&until=&group=&version=&sprint=&assignee=&status=``
answers :meth:`specivo.services.timeline_service.TimelineService.build`:

- ``since`` / ``until``: the shared time window (an ISO date or date-time,
  read in your time zone; a date in ``until`` counts through that day). A
  missing end is the earliest start (or latest due) of the matching open
  issues, padded by a week (``window.default`` is then true: issues
  outside it, such as old closed ones, are not listed). 422 for a reversed
  window.
- ``group``: ``version`` (default), ``parent``, ``assignee`` or ``none``.
- ``version`` / ``sprint``: an id or ``none`` (a version of a project where
  you may not view issues answers 404, as an unknown version); ``assignee``:
  a login, ``me`` or ``none`` (a person you may not list answers 404, as an
  unknown login);
  ``status``: ``open``, ``closed``, ``all`` (default), a status id or name.

Each row names its own ``assignee`` (login and name, only someone you may
list) and ``version`` (id and name, only of a project you may read); null
otherwise.

At most 500 rows (``truncated``) and 500 unscheduled issues. A project that
does not exist and one you may not read answer the same 404. Read-only;
answered with ``Cache-Control: private, no-store``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, Response

from specivo.api.time_window import TIME_RANGE
from specivo.core.database import DbSession
from specivo.core.security import get_current_user
from specivo.core.time_window import TimeWindow
from specivo.models.user import User
from specivo.schemas.timeline import TimelineOut
from specivo.services.calendar_model import MAX_SCOPE_CHARS
from specivo.services.timeline_service import TimelineFilters, TimelineService

router = APIRouter(prefix="/projects", tags=["calendar"])
_timeline = TimelineService()


@router.get("/{key}/timeline/", response_model=TimelineOut)
async def project_timeline(
    db: DbSession,
    response: Response,
    key: str = Path(max_length=MAX_SCOPE_CHARS, description="The project key"),
    window: TimeWindow = TIME_RANGE,
    group: str | None = Query(None, max_length=20, description="version (default), parent, assignee or none"),
    version: str | None = Query(None, max_length=20, description="A version id, or none for issues without one"),
    sprint: str | None = Query(None, max_length=20, description="A sprint id, or none for issues without one"),
    assignee: str | None = Query(None, max_length=MAX_SCOPE_CHARS, description="A login, me, or none (unassigned)"),
    status: str | None = Query(
        None, max_length=100, description="open, closed, all (default), a status id or a status name"
    ),
    current_user: User = Depends(get_current_user),
) -> TimelineOut:
    """Rows, dependencies, markers and unscheduled issues of the project's timeline; see the module docstring."""
    filters = TimelineFilters(window=window, version=version, sprint=sprint, assignee=assignee, status=status)
    timeline = await _timeline.build(db, current_user, key, filters, group)
    # Private titles: no shared or stored copy.
    response.headers["Cache-Control"] = "private, no-store"
    return TimelineOut.model_validate(timeline.as_dict())
