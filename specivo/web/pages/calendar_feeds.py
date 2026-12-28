"""My account, Calendar feeds: ``/my/calendar-feeds/``.

A person's secret ICS feed URLs: the list (name, what it covers, created, last
used, the token's first characters), a form for a new feed, and Rotate and
Revoke per feed. Plain server-rendered forms on top of
:class:`~specivo.services.calendar_feed_service.CalendarFeedService`.

The full URL is a long-lived read credential, so it is shown exactly once: in
the answer to the POST that created or rotated the feed, and nowhere else. It
is never put in a redirect, a notice code, a cookie or the session, so a
reload or a later visit shows only the prefix. Every answer of the page
carries ``Cache-Control: no-store`` (no copy in the browser cache or on a
shared proxy) and ``Referrer-Policy: no-referrer``. The page's script
replaces the POST's history entry with the plain page address, so reloading
does not post the form again.

``?scope=project&project=KEY`` (or ``?scope=me``) fills the form in: the
calendar pages link here with :func:`calendar_feeds_link` from
``components/calendar_feeds.html``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Query, Request, Response
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError
from specivo.models.calendar_feed import NAME_MAX, SCOPE_PROJECT, CalendarFeed
from specivo.models.user import User
from specivo.schemas.calendar_feed import CalendarFeedCreate
from specivo.services.calendar_feed_service import (
    MAX_ACTIVE_FEEDS,
    CalendarFeedService,
    feed_out,
    feed_url,
    feeds_enabled,
    new_feed_kinds,
)
from specivo.services.calendar_model import SCOPE_ME
from specivo.services.ics_service import (
    FEED_ISSUES,
    FEED_MEETINGS,
    FEED_RECURRING,
    FEED_REQUESTS,
    FEED_SPRINTS,
    FEED_VERSIONS,
    ISSUE_SPANS,
    SPAN_DUE,
    feed_kinds,
)
from specivo.web.deps import WebUser, get_templates, redirect_to

router = APIRouter(tags=["web-calendar-feeds"], include_in_schema=False)
_service = CalendarFeedService()

PAGE_PATH = "/my/calendar-feeds/"
#: Headers of every answer of the page (see the module docstring).
PAGE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_NOTICES = frozenset({"revoked"})
#: The built-in kinds first, in this order; kinds added later follow by name.
_KIND_ORDER = (FEED_ISSUES, FEED_MEETINGS, FEED_REQUESTS, FEED_VERSIONS, FEED_SPRINTS, FEED_RECURRING)


@dataclass(slots=True)
class FeedForm:
    """What the "New feed" form holds, as typed."""

    name: str = ""
    scope: str = SCOPE_ME
    project: str = ""
    kinds: list[str] = field(default_factory=list)
    issue_span: str = SPAN_DUE


@dataclass(slots=True)
class Reveal:
    """The URL of a feed just created or rotated, shown in this answer only."""

    name: str
    url: str
    rotated: bool


@dataclass(slots=True)
class PageState:
    """What one rendering of the page shows besides the list."""

    form: FeedForm
    errors: dict[str, str] = field(default_factory=dict)
    reveal: Reveal | None = None
    notice: str = ""
    status_code: int = 200


def ordered_kinds(kinds: frozenset[str] | set[str] | list[str]) -> list[str]:
    """*kinds* in display order: the built-in ones first, then the rest by name."""
    known = [k for k in _KIND_ORDER if k in kinds]
    return known + sorted(k for k in kinds if k not in _KIND_ORDER)


def _blank_form(scope: str, project: str) -> FeedForm:
    wants_project = scope == SCOPE_PROJECT
    return FeedForm(
        scope=SCOPE_PROJECT if wants_project else SCOPE_ME,
        project=project.strip()[:100] if wants_project else "",
        kinds=ordered_kinds(new_feed_kinds(scope)),
    )


async def _read_form(
    name: str = Form(""),
    scope: str = Form(SCOPE_ME),
    project: str = Form(""),
    kinds: list[str] = Form([]),
    issue_span: str = Form(SPAN_DUE),
) -> FeedForm:
    """The posted form; values outside the choices fall back to the defaults."""
    return FeedForm(
        name=name.strip(),
        scope=scope if scope in (SCOPE_ME, SCOPE_PROJECT) else SCOPE_ME,
        project=project.strip() if scope == SCOPE_PROJECT else "",
        kinds=[k for k in kinds if k],
        issue_span=issue_span if issue_span in ISSUE_SPANS else SPAN_DUE,
    )


def _form_errors(form: FeedForm) -> dict[str, str]:
    """Field errors the page reports itself, before the service is asked."""
    errors: dict[str, str] = {}
    if not form.name:
        errors["name"] = "name_required"
    elif len(form.name) > NAME_MAX:
        errors["name"] = "name_too_long"
    if form.scope == SCOPE_PROJECT and not form.project:
        errors["project"] = "project_required"
    if not form.kinds:
        errors["kinds"] = "kinds_required"
    return errors


def _feed_row(feed: CalendarFeed, project_key: str | None) -> dict[str, Any]:
    """A list row: the feed as REST lists it, with its kinds in display order."""
    row = feed_out(feed, project_key).model_dump()
    row["kinds"] = ordered_kinds(row["kinds"])
    row["project"] = project_key or ""
    return row


async def _render(request: Request, db: AsyncSession, user: User, state: PageState) -> Response:
    feeds = [_feed_row(feed, key) for feed, key in await _service.list(db, user)]
    return get_templates().TemplateResponse(
        request,
        "pages/my/calendar_feeds.html",
        context={
            "user": user,
            "active_page": "calendar-feeds",
            "feeds": feeds,
            "enabled": await feeds_enabled(db),
            "limit_reached": len(feeds) >= MAX_ACTIVE_FEEDS,
            "max_feeds": MAX_ACTIVE_FEEDS,
            "kind_choices": ordered_kinds(feed_kinds()),
            "form": state.form,
            "errors": state.errors,
            "reveal": state.reveal,
            "notice": state.notice if state.notice in _NOTICES else "",
            "page_path": PAGE_PATH,
            "name_max": NAME_MAX,
        },
        status_code=state.status_code,
        headers=PAGE_HEADERS,
    )


async def _create(db: AsyncSession, user: User, form: FeedForm, request: Request) -> PageState:
    """Create the feed the form describes: the page with its URL, or the form with its errors."""
    errors = _form_errors(form)
    if errors:
        return PageState(form=form, errors=errors, status_code=422)
    try:
        data = CalendarFeedCreate(
            name=form.name,
            scope=form.scope,
            project=form.project or None,
            kinds=form.kinds,
            issue_span=form.issue_span,
        )
        feed, _key, token = await _service.create(db, user, data, request)
    except NotFoundError:
        return PageState(form=form, errors={"project": "project_not_found"}, status_code=422)
    except AppError as exc:
        if exc.field == "kinds":
            return PageState(form=form, errors={"kinds": "kinds_unknown"}, status_code=422)
        return PageState(form=form, errors={"form": exc.code}, status_code=exc.status_code)
    except PydanticValidationError:
        return PageState(form=form, errors={"form": "invalid"}, status_code=422)
    return PageState(form=_blank_form(SCOPE_ME, ""), reveal=Reveal(name=feed.name, url=feed_url(token), rotated=False))


@router.get(PAGE_PATH, response_model=None)
async def calendar_feeds_page(
    request: Request,
    user: WebUser,
    db: AsyncSession = DB_SESSION,
    notice: str = Query(""),
    scope: str = Query(""),
    project: str = Query(""),
) -> Response:
    """The signed-in person's feeds and the "New feed" form (filled in from ``?scope=`` and ``?project=``)."""
    return await _render(request, db, user, PageState(form=_blank_form(scope, project), notice=notice))


@router.post(PAGE_PATH + "new/", response_model=None)
async def create_calendar_feed(
    request: Request,
    user: WebUser,
    form: Annotated[FeedForm, Depends(_read_form)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Create a feed and show its URL, this once."""
    return await _render(request, db, user, await _create(db, user, form, request))


@router.post(PAGE_PATH + "{feed_id}/rotate/", response_model=None)
async def rotate_calendar_feed(
    request: Request,
    user: WebUser,
    feed_id: int,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Give a feed a new URL and show it, this once; the old URL stops working. 404 for a feed not yours."""
    blank = _blank_form(SCOPE_ME, "")
    try:
        feed, _key, token = await _service.rotate(db, user, feed_id, request)
    except NotFoundError:
        raise
    except AppError as exc:
        state = PageState(form=blank, errors={"form": exc.code}, status_code=exc.status_code)
        return await _render(request, db, user, state)
    reveal = Reveal(name=feed.name, url=feed_url(token), rotated=True)
    return await _render(request, db, user, PageState(form=blank, reveal=reveal))


@router.post(PAGE_PATH + "{feed_id}/revoke/", response_model=None)
async def revoke_calendar_feed(
    request: Request,
    user: WebUser,
    feed_id: int,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Revoke a feed: its URL answers 404 from now on. 404 for a feed not yours."""
    await _service.revoke(db, user, feed_id, request)
    response = redirect_to(PAGE_PATH + "?notice=revoked", status_code=303)
    response.headers.update(PAGE_HEADERS)
    return response
