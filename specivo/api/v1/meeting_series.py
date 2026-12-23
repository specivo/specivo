"""Meeting series API: series, their occurrences, materialising one, and the next meeting's agenda.

All routes are under ``/projects/{key}/meeting-series/`` and address a series
by its id. With the meetings module off, or without ``view_meetings``, every
route answers 404; a series the caller may not open (restricted to its
participants) is 404 too, with its occurrences and agenda, and is left out
of lists. An agent acting for a person opens only what that person may open
too. Writes need ``manage_meetings`` (deleting: ``delete_meetings``) and
answer 403 without it. See ``specivo.services.meeting_series_access`` and
``meeting_series_service``.

``GET /{id}/occurrences/?from=&to=`` lists at most a year (422 beyond);
``POST /{id}/occurrences/`` materialises one occurrence (201 when the meeting
is created, 200 with the existing one), and with ``cancel`` creates or marks
it cancelled. ``GET /{id}/agenda/`` is the agenda of the next occurrence that
is not cancelled, or of ``occurrence_at``.

``GET /{id}/speakers/`` lists the speaker labels the series remembers (a label
mapped by hand in one meeting is mapped at the next import), to whoever opens
the series, as the series page does; ``DELETE /{id}/speakers/{memory_id}/``
forgets one (``manage_meetings``, audited as a change of the series), 404 for
a label the series does not remember. A series' ``hidden_topics`` counts the
standing topics the caller may not see; an edit keeps them.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeries
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.meeting import MeetingOut
from specivo.schemas.meeting_series import (
    AgendaOut,
    MaterialiseIn,
    MeetingSeriesCreate,
    MeetingSeriesOut,
    MeetingSeriesUpdate,
    OccurrencesOut,
    SeriesSpeakersOut,
)
from specivo.services.meeting_access import require_access
from specivo.services.meeting_link_service import MeetingLinkService
from specivo.services.meeting_series_access import open_series
from specivo.services.meeting_series_agenda import MeetingAgendaService
from specivo.services.meeting_series_memory import forget, speakers_out
from specivo.services.meeting_series_service import MeetingSeriesService, window
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService

router = APIRouter(tags=["meeting-series"])
_projects = ProjectService()
_series = MeetingSeriesService()
_agenda = MeetingAgendaService()
_meetings = MeetingService()
_links = MeetingLinkService()

_BASE = "/projects/{project_key}/meeting-series"


async def _project(
    db: AsyncSession, project_key: str, user: User, request: Request, permission: Permission = Permission.VIEW_MEETINGS
) -> Project:
    """The project, if the caller may reach it and read its meetings (404), and holds *permission* (403)."""
    project = await _projects.get_readable_by_key(db, project_key.upper(), user)
    await require_access(db, user, project, request=request)
    if permission is not Permission.VIEW_MEETINGS:
        await require_access(db, user, project, permission, request=request)
    return project


async def _find(
    db: AsyncSession,
    project_key: str,
    series_id: int,
    user: User,
    request: Request,
    permission: Permission = Permission.VIEW_MEETINGS,
) -> tuple[Project, MeetingSeries]:
    """The series the caller may open (404, audited for an agent stopped by its person on a write), then 403."""
    project = await _projects.get_readable_by_key(db, project_key.upper(), user)
    return project, await open_series(db, project, series_id, user, permission, request=request)


async def _one_out(db: AsyncSession, project: Project, series: MeetingSeries, user: User) -> MeetingSeriesOut:
    return (await _series.to_out(db, project, [series], user, datetime.now(UTC)))[0]


async def _meeting_out(db: AsyncSession, project: Project, meeting: Meeting, user: User) -> MeetingOut:
    out = (await _meetings.to_out(db, project, [meeting], user))[0]
    out.links = await _links.list_for_reader(db, meeting, user)
    return out


@router.get(f"{_BASE}/", response_model=PaginatedResponse[MeetingSeriesOut])
async def list_series(
    project_key: str,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    q: str = Query("", max_length=200, description="Only series whose name contains this, ignoring case"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[MeetingSeriesOut]:
    """The project's meeting series the caller may open, by name."""
    project = await _project(db, project_key, current_user, request)
    rows, total = await _series.list_for_reader(db, project, current_user, offset, limit, q)
    items = await _series.to_out(db, project, rows, current_user, datetime.now(UTC))
    return PaginatedResponse(total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_BASE}/", response_model=MeetingSeriesOut, status_code=status.HTTP_201_CREATED)
async def create_series(
    project_key: str,
    data: MeetingSeriesCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingSeriesOut:
    project = await _project(db, project_key, current_user, request, Permission.MANAGE_MEETINGS)
    series = await _series.create(db, project, data, current_user)
    await db.refresh(series)
    return await _one_out(db, project, series, current_user)


@router.get(f"{_BASE}/{{series_id}}/", response_model=MeetingSeriesOut)
async def get_series(
    project_key: str,
    series_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingSeriesOut:
    project, series = await _find(db, project_key, series_id, current_user, request)
    return await _one_out(db, project, series, current_user)


@router.patch(f"{_BASE}/{{series_id}}/", response_model=MeetingSeriesOut)
async def update_series(
    project_key: str,
    series_id: int,
    data: MeetingSeriesUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingSeriesOut:
    project, series = await _find(db, project_key, series_id, current_user, request, Permission.MANAGE_MEETINGS)
    series = await _series.update(db, project, series, data, current_user)
    await db.refresh(series)
    return await _one_out(db, project, series, current_user)


@router.delete(f"{_BASE}/{{series_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_series(
    project_key: str,
    series_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    _project_row, series = await _find(db, project_key, series_id, current_user, request, Permission.DELETE_MEETINGS)
    await _series.delete(db, series, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(f"{_BASE}/{{series_id}}/occurrences/", response_model=OccurrencesOut, response_model_by_alias=True)
async def list_occurrences(
    project_key: str,
    series_id: int,
    request: Request,
    date_from: datetime | None = Query(None, alias="from", description="Start (inclusive); now by default"),
    date_to: datetime | None = Query(None, alias="to", description="End (inclusive); 90 days on by default"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> OccurrencesOut:
    """The series' occurrences in a window of at most 366 days; a time without an offset is UTC."""
    _project_row, series = await _find(db, project_key, series_id, current_user, request)
    start, end = window(date_from, date_to, datetime.now(UTC))
    items = await _series.occurrences(db, series, start, end, current_user)
    return OccurrencesOut(series_id=series.id, window_from=start, window_to=end, items=items)


@router.post(f"{_BASE}/{{series_id}}/occurrences/", response_model=MeetingOut, status_code=status.HTTP_201_CREATED)
async def materialise_occurrence(
    project_key: str,
    series_id: int,
    data: MaterialiseIn,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    """The meeting of one occurrence: created (201) with the series' defaults, or the existing one (200)."""
    project, series = await _find(db, project_key, series_id, current_user, request, Permission.MANAGE_MEETINGS)
    meeting, created = await _series.materialise(
        db, project, series, data.occurrence_at, current_user, cancel=data.cancel
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    await db.refresh(meeting)
    return await _meeting_out(db, project, meeting, current_user)


@router.get(f"{_BASE}/{{series_id}}/agenda/", response_model=AgendaOut)
async def series_agenda(
    project_key: str,
    series_id: int,
    request: Request,
    occurrence_at: datetime | None = Query(None, description="An occurrence; the next one by default"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> AgendaOut:
    """The agenda of the series' next occurrence that is not cancelled (or of ``occurrence_at``)."""
    project, series = await _find(db, project_key, series_id, current_user, request)
    target = await _series.agenda_for_occurrence(db, series, occurrence_at, current_user, datetime.now(UTC))
    return await _agenda.build(db, project, target, current_user)


@router.get(f"{_BASE}/{{series_id}}/speakers/", response_model=SeriesSpeakersOut)
async def list_series_speakers(
    project_key: str,
    series_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SeriesSpeakersOut:
    """The speaker labels the series remembers, by label, each with who it maps to."""
    _project_row, series = await _find(db, project_key, series_id, current_user, request)
    return await speakers_out(db, series, current_user)


@router.delete(f"{_BASE}/{{series_id}}/speakers/{{memory_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def forget_series_speaker(
    project_key: str,
    series_id: int,
    memory_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Forget one remembered label: the next import no longer maps it by itself."""
    _project_row, series = await _find(db, project_key, series_id, current_user, request, Permission.MANAGE_MEETINGS)
    await forget(db, series, memory_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
