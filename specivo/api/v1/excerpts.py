"""Excerpts API: the citable selections of a meeting's passages (one or more parts in time order).

Under ``/projects/{key}/meetings/{n}/excerpts/`` (a meeting is found as on
every meetings route, ``meeting_lookup.find_meeting``: 404 for a meeting the
caller may not open, for an agent also one its person may not open):

- ``GET excerpts/`` (paged) and ``GET excerpts/{id}/``: needs only to open
  the meeting; an excerpt of another meeting is 404.
- ``POST excerpts/``: make one (``title``, ``parts``); ``manage_meetings``
  (403); 404 for an unknown passage, 422 ``bad_passage_range``,
  ``bad_link_span``, ``excerpt_too_many_parts``.
- ``PATCH excerpts/{id}/``: a new title, and/or all parts replaced;
  ``manage_meetings``, and for new parts the rights to change every quote of
  it (403 ``excerpt_links_not_changeable``).
- ``DELETE excerpts/{id}/``: ``manage_meetings``; 409 ``excerpt_in_use``
  while anything points at it.

Links, issues, decisions and action items name an excerpt by ``excerpt_id``,
or make one on the spot from ``parts``. See ``specivo.services.excerpt_service``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.excerpt import ExcerptCreate, ExcerptOut, ExcerptUpdate
from specivo.services.excerpt_service import ExcerptService, excerpts_out
from specivo.services.meeting_lookup import find_meeting
from specivo.services.permission_service import Permission

router = APIRouter(tags=["meetings"])
_excerpts = ExcerptService()

_BASE = "/projects/{project_key}/meetings/{number}/excerpts"


async def _meeting(
    db: AsyncSession, project_key: str, number: int, user: User, permission: Permission, request: Request
) -> Meeting:
    _project, meeting = await find_meeting(db, project_key, number, user, permission, request=request)
    return meeting


@router.get(f"{_BASE}/", response_model=PaginatedResponse[ExcerptOut])
async def list_excerpts(
    project_key: str,
    number: int,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[ExcerptOut]:
    """A page of the meeting's excerpts, in the reading order of their first passages."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    items, total = await _excerpts.list(db, meeting, current_user, offset=offset, limit=limit)
    return PaginatedResponse[ExcerptOut](total_count=total, offset=offset, limit=limit, items=items)


@router.get(f"{_BASE}/{{excerpt_id}}/", response_model=ExcerptOut)
async def get_excerpt(
    project_key: str,
    number: int,
    excerpt_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ExcerptOut:
    """One excerpt of the meeting with its parts."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    return await _excerpts.get(db, meeting, excerpt_id, current_user)


@router.post(f"{_BASE}/", response_model=ExcerptOut, status_code=status.HTTP_201_CREATED)
async def create_excerpt(
    project_key: str,
    number: int,
    data: ExcerptCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ExcerptOut:
    """Make an excerpt of the meeting from parts (sorted by time, overlapping or touching parts merged)."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    ref = await _excerpts.create(db, meeting, data, current_user)
    return (await excerpts_out(db, current_user, meeting.project_id, [ref]))[0]


@router.patch(f"{_BASE}/{{excerpt_id}}/", response_model=ExcerptOut)
async def update_excerpt(
    project_key: str,
    number: int,
    excerpt_id: int,
    data: ExcerptUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ExcerptOut:
    """Change an excerpt's title and/or replace its parts (every quote of it changes with them)."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    ref = await _excerpts.update(db, meeting, excerpt_id, data, current_user)
    return (await excerpts_out(db, current_user, meeting.project_id, [ref]))[0]


@router.delete(f"{_BASE}/{{excerpt_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_excerpt(
    project_key: str,
    number: int,
    excerpt_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete an excerpt nothing points at; 409 ``excerpt_in_use`` otherwise."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    await _excerpts.delete(db, meeting, excerpt_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
