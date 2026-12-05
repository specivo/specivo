"""Calendar feeds API: your secret ICS feed URLs.

- ``GET /api/v1/calendar-feeds/``: your active feeds, newest first, with the
  token's first 8 characters (``token_prefix``), never the token or the URL.
- ``POST /api/v1/calendar-feeds/``: a new feed (``name``, ``scope`` ``me`` or
  ``project`` with ``project``, ``kinds``, ``issue_span``); 201 with ``url``,
  shown this once. A signed-in session only: an API key gets 403
  ``api_key_not_allowed`` (a feed URL is a long-lived read credential). 403
  ``calendar_feeds_disabled`` when the administrator turned feeds off; 422
  ``calendar_feed_limit`` past 20 active feeds; 404 for a project you may not
  read.
- ``PATCH /api/v1/calendar-feeds/{id}/``: rename it or change what it includes.
- ``DELETE /api/v1/calendar-feeds/{id}/``: revoke it; its URL answers 404.
- ``POST /api/v1/calendar-feeds/{id}/rotate/``: a new URL (shown once); the
  old one answers 404. Session only, like creation.

Another person's feed, and a revoked one, answer 404. A key limited to some
projects cannot use these routes at all (account-wide, like API keys).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response, status

from specivo.api.v1.admin import refuse_api_key
from specivo.core.database import DbSession
from specivo.core.security import get_account_user
from specivo.models.calendar_feed import CalendarFeed
from specivo.models.user import User
from specivo.schemas.calendar_feed import CalendarFeedCreate, CalendarFeedCreated, CalendarFeedOut, CalendarFeedPatch
from specivo.services.calendar_feed_service import CalendarFeedService, feed_url
from specivo.services.ics_service import FeedOptions

router = APIRouter(prefix="/calendar-feeds", tags=["calendar"])
_service = CalendarFeedService()

_SESSION_ONLY: dict[int | str, dict[str, Any]] = {
    403: {"description": "Called with an API key (api_key_not_allowed), or feeds are off"}
}


def _out(feed: CalendarFeed, project_key: str | None) -> CalendarFeedOut:
    options = FeedOptions.from_stored(feed.options)
    return CalendarFeedOut(
        id=feed.id,
        name=feed.name,
        scope=feed.scope,
        project=project_key,
        kinds=sorted(options.kinds),
        issue_span=options.issue_span,
        token_prefix=feed.token_prefix,
        created_at=feed.created_at,
        last_accessed_at=feed.last_accessed_at,
    )


def _created(feed: CalendarFeed, project_key: str | None, token: str) -> CalendarFeedCreated:
    return CalendarFeedCreated(**_out(feed, project_key).model_dump(), url=feed_url(token))


@router.get("/", response_model=list[CalendarFeedOut])
async def list_feeds(db: DbSession, current_user: Annotated[User, Depends(get_account_user)]) -> list[CalendarFeedOut]:
    """Your active feeds, newest first (no token, no URL)."""
    return [_out(feed, key) for feed, key in await _service.list(db, current_user)]


@router.post("/", response_model=CalendarFeedCreated, status_code=status.HTTP_201_CREATED, responses=_SESSION_ONLY)
async def create_feed(
    body: CalendarFeedCreate,
    request: Request,
    db: DbSession,
    current_user: Annotated[User, Depends(get_account_user)],
) -> CalendarFeedCreated:
    """Create a feed; ``url`` is in this answer only. Signed-in session only."""
    refuse_api_key(request)
    feed, key, token = await _service.create(db, current_user, body, request)
    await db.refresh(feed)
    return _created(feed, key, token)


@router.patch("/{feed_id}/", response_model=CalendarFeedOut)
async def update_feed(
    feed_id: int,
    body: CalendarFeedPatch,
    db: DbSession,
    current_user: Annotated[User, Depends(get_account_user)],
) -> CalendarFeedOut:
    """Rename your feed or change what it includes."""
    feed, key = await _service.update(db, current_user, feed_id, body)
    return _out(feed, key)


@router.delete("/{feed_id}/", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_feed(
    feed_id: int,
    request: Request,
    db: DbSession,
    current_user: Annotated[User, Depends(get_account_user)],
) -> Response:
    """Revoke your feed: its URL answers 404 from now on."""
    await _service.revoke(db, current_user, feed_id, request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{feed_id}/rotate/", response_model=CalendarFeedCreated, responses=_SESSION_ONLY)
async def rotate_feed(
    feed_id: int,
    request: Request,
    db: DbSession,
    current_user: Annotated[User, Depends(get_account_user)],
) -> CalendarFeedCreated:
    """Give your feed a new URL (in this answer only); the old URL answers 404. Signed-in session only."""
    refuse_api_key(request)
    feed, key, token = await _service.rotate(db, current_user, feed_id, request)
    return _created(feed, key, token)
