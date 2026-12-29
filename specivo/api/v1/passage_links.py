"""Passage links API: link excerpts to issues and pages, create issues from them, and read meeting quotes.

Under ``/projects/{key}/meetings/{n}/`` (a meeting is found as on every
meetings route, ``meeting_lookup.find_meeting``: 404 for a meeting the caller
may not open, for an agent also one its person may not open). A write names a
selection of the meeting's passages: ``excerpt_id`` or ``parts``
(``specivo.schemas.excerpt``).

- ``GET passage-links/`` (``?passage=``: only links whose excerpt takes in
  that passage): the meeting's links whose targets the caller may see;
  needs only to open the meeting.
- ``POST passage-links/``: link (``target``, ``link_type`` and the
  selection); ``manage_meetings``, and ``edit_issues`` / ``manage_wiki`` on
  the target (403); a target the caller may not see is 404; 422
  ``link_exists``, ``bad_passage_range``, ``bad_link_span``,
  ``excerpt_too_many_parts``.
- ``DELETE passage-links/{id}/``, ``POST passage-links/{id}/confirm/``,
  ``POST passage-links/{id}/reject/``: the same checks; confirm and reject
  only for a link nobody made on purpose (422 ``link_not_pending``).
- ``POST excerpt-issue/``: create an issue from the selection;
  ``add_issues`` in the issue's project (403); ``copy_quote`` defaults to
  false for a meeting of its participants only, and is ignored in a meeting
  with redactions (only the link and anchor; ``quote_not_copied_reason``).

Quotes of an issue or page (``conversation_quotes``), of meetings and chats:
``GET /issues/{ref}/conversation-quotes/`` and
``GET /projects/{key}/wiki/{slug}/conversation-quotes/``; of meetings alone, for the
Meetings block (``passage_link_reads``):
``GET /issues/{ref}/meeting-quotes/`` and
``GET /projects/{key}/wiki/{slug}/meeting-quotes/``. 404 for an item the
caller may not see; otherwise only the quotes of what the caller may
open, and nothing (no row, no count) of any other.

See ``specivo.services.passage_link_service`` and ``passage_link_rules``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.security import get_current_user
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.passage_link import (
    ConversationQuoteOut,
    MeetingQuoteOut,
    PassageIssueCreate,
    PassageIssueOut,
    PassageLinkCreate,
    PassageLinkOut,
)
from specivo.services import conversation_quotes, passage_link_reads
from specivo.services.entity_link_types import wiki_ref
from specivo.services.meeting_link_service import resolve_target
from specivo.services.meeting_lookup import find_meeting
from specivo.services.passage_link_service import PassageLinkService
from specivo.services.permission_service import Permission

router = APIRouter(tags=["meetings"])
_links = PassageLinkService()

_BASE = "/projects/{project_key}/meetings/{number}"


async def _meeting(
    db: AsyncSession, project_key: str, number: int, user: User, permission: Permission, request: Request
) -> Meeting:
    _project, meeting = await find_meeting(db, project_key, number, user, permission, request=request)
    return meeting


async def _out(db: AsyncSession, link: PassageLink, reader: User) -> PassageLinkOut:
    """The link as *reader* sees it (they could see its target a moment ago)."""
    out = await passage_link_reads.link_out(db, link, reader)
    if out is None:
        # Only for an issue created by someone who may add issues but not see this one: refused, rolled back.
        raise PermissionDeniedError(_("You could not see the item this link would point at"))
    return out


@router.get(f"{_BASE}/passage-links/", response_model=PaginatedResponse[PassageLinkOut])
async def list_passage_links(
    project_key: str,
    number: int,
    request: Request,
    passage: int | None = Query(None, gt=0, description="Only the links whose excerpt takes in this passage"),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[PassageLinkOut]:
    """A page of the meeting's passage links in reading order; links to items the caller may not see do not count."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    items, total = await passage_link_reads.links_for_reader(
        db, meeting, current_user, passage, offset=offset, limit=limit
    )
    return PaginatedResponse[PassageLinkOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_BASE}/passage-links/", response_model=PassageLinkOut, status_code=status.HTTP_201_CREATED)
async def link_passages(
    project_key: str,
    number: int,
    data: PassageLinkCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PassageLinkOut:
    """Link a selection of the meeting's passages (an excerpt, or parts) to an issue or a wiki page."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    link = await _links.link(db, meeting, data, current_user)
    return await _out(db, link, current_user)


@router.delete(f"{_BASE}/passage-links/{{link_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_passage(
    project_key: str,
    number: int,
    link_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Remove a passage link (a rule link comes back with the next change unless it is rejected instead)."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    await _links.unlink(db, meeting, link_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(f"{_BASE}/passage-links/{{link_id}}/confirm/", response_model=PassageLinkOut)
async def confirm_passage_link(
    project_key: str,
    number: int,
    link_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PassageLinkOut:
    """Confirm a link the rule or a model made; 422 ``link_not_pending`` for one made on purpose."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    link = await _links.confirm(db, meeting, link_id, current_user)
    return await _out(db, link, current_user)


@router.post(f"{_BASE}/passage-links/{{link_id}}/reject/", response_model=PassageLinkOut)
async def reject_passage_link(
    project_key: str,
    number: int,
    link_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PassageLinkOut:
    """Reject a link the rule or a model made: it stays, rejected, so it is not made again."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    link = await _links.reject(db, meeting, link_id, current_user)
    return await _out(db, link, current_user)


@router.post(f"{_BASE}/excerpt-issue/", response_model=PassageIssueOut, status_code=status.HTTP_201_CREATED)
async def create_issue_from_passages(
    project_key: str,
    number: int,
    data: PassageIssueCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PassageIssueOut:
    """Create an issue from a selection of passages, linked ``created_from``; 403 without ``add_issues``."""
    _project, meeting = await find_meeting(
        db, project_key, number, current_user, Permission.VIEW_MEETINGS, request=request, audit_reads=True
    )
    made = await _links.create_issue(db, meeting, data, current_user)
    out = await _out(db, made.link, current_user)
    return PassageIssueOut(
        issue_id=made.issue.id,
        issue_ref=made.issue.display_key,
        url=out.url,
        quote_copied=made.copied,
        quote_not_copied_reason=made.not_copied_reason,
        link=out,
    )


async def _quotes(
    db: AsyncSession, ref: str, user: User, offset: int, limit: int
) -> PaginatedResponse[MeetingQuoteOut]:
    item = await resolve_target(db, user, ref)
    items, total = await passage_link_reads.quotes_for(db, item, user, offset=offset, limit=limit)
    return PaginatedResponse[MeetingQuoteOut](total_count=total, offset=offset, limit=limit, items=items)


@router.get("/issues/{issue_ref}/meeting-quotes/", response_model=PaginatedResponse[MeetingQuoteOut])
async def issue_meeting_quotes(
    issue_ref: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[MeetingQuoteOut]:
    """The quotes of meetings linked to the issue, only of meetings the caller may open; 404 for a hidden issue."""
    return await _quotes(db, issue_ref, current_user, offset, limit)


@router.get("/projects/{project_key}/wiki/{slug}/meeting-quotes/", response_model=PaginatedResponse[MeetingQuoteOut])
async def page_meeting_quotes(
    project_key: str,
    slug: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[MeetingQuoteOut]:
    """The quotes of meetings linked to the page, only of meetings the caller may open; 404 for a hidden page."""
    return await _quotes(db, wiki_ref(project_key.upper(), slug), current_user, offset, limit)


async def _conversation_quotes(
    db: AsyncSession, ref: str, user: User, offset: int, limit: int
) -> PaginatedResponse[ConversationQuoteOut]:
    item = await resolve_target(db, user, ref)
    items, total = await conversation_quotes.quotes_for_item(db, item, user, offset=offset, limit=limit)
    return PaginatedResponse[ConversationQuoteOut](total_count=total, offset=offset, limit=limit, items=items)


@router.get("/issues/{issue_ref}/conversation-quotes/", response_model=PaginatedResponse[ConversationQuoteOut])
async def issue_conversation_quotes(
    issue_ref: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[ConversationQuoteOut]:
    """The quotes of meetings and chats linked to the issue, only of those the caller may open; 404 if hidden."""
    return await _conversation_quotes(db, issue_ref, current_user, offset, limit)


@router.get(
    "/projects/{project_key}/wiki/{slug}/conversation-quotes/",
    response_model=PaginatedResponse[ConversationQuoteOut],
)
async def page_conversation_quotes(
    project_key: str,
    slug: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[ConversationQuoteOut]:
    """The quotes of meetings and chats linked to the page, only of those the caller may open; 404 if hidden."""
    return await _conversation_quotes(db, wiki_ref(project_key.upper(), slug), current_user, offset, limit)
