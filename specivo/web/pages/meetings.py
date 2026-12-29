"""Meeting pages: a project's meetings, one meeting with its transcript, and the create and edit form.

- ``/projects/{key}/meetings/``: upcoming meetings (soonest first) and past
  ones (latest first, paged), filtered by period and by transcript.
- ``/projects/{key}/meetings/new/`` and ``/{n}/edit/``: the form
  (:mod:`specivo.web.meeting_form`); a form that fails validation comes back
  with what was typed and the errors (422). Its Version and Sprint fields
  search ``/projects/{key}/meeting-form/versions/`` and ``.../sprints/``
  (``?meeting=`` adds that meeting's own), which offer what the form accepts
  (``services.meeting_form_choices``).
- ``/projects/{key}/meetings/{n}/``: the meeting, with the tabs Transcript
  (the default), Summary and outcomes, Links and History (``?tab=``). The
  transcript shows its first 200 passages; the rest load through
  ``web.partials.meetings`` as the reader scrolls, and ``#p34`` scrolls to
  passage 34 and highlights it (``frontend/js/modules/transcript.js``).
  People with ``manage_meetings`` get review mode and Mark verified
  (``transcript-review.js``), which write through the meetings REST routes;
  the History tab lists the changes, latest first, 50 a page (``?page=``,
  the pager swaps the tab in place with htmx), ``?passage=`` those of one
  passage, with a word diff of each edit (``services.meeting_history``).
- ``POST /{n}/links/`` and ``/{n}/links/{id}/delete/``: attach an issue or a
  page, detach one.

Access is decided as on the REST routes (``meeting_lookup.find_meeting``,
``meeting_access.require_access``): with the module off, without
``view_meetings``, or for a meeting the reader may not open, every page is
404; writing needs ``manage_meetings`` (403), and the pages show no write
control without it. Signed-out visitors go to the login page. Every answer
is ``private, no-store``: transcripts are private.

Transcript text and speaker labels are plain text: the templates print
them escaped, never as Markdown.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.meeting import STATUS_SCHEDULED, STATUSES, TRANSCRIPT_NONE, VISIBILITIES, Meeting
from specivo.models.sprint import Sprint
from specivo.services import quote_copies
from specivo.services.api_key_scope import is_global_admin
from specivo.services.meeting_access import require_access
from specivo.services.meeting_form_choices import MAX_PAGE, Choice, MeetingFormChoices
from specivo.services.meeting_history import history_rows
from specivo.services.meeting_link_service import MeetingLinkService
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_media_reprobe import can_reprobe
from specivo.services.meeting_pages import HISTORY_PAGE_SIZE, PERIOD_DAYS, ListQuery, MeetingPageService
from specivo.services.meeting_proposal_review import open_count
from specivo.services.meeting_series_pages import MeetingSeriesPageService
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission
from specivo.services.version_service import VersionService
from specivo.web.deps import ProjectForReader, WebUser, readable_project, redirect_to
from specivo.web.meeting_form import (
    MAX_DB_INT,
    FormError,
    MeetingForm,
    blank_form,
    form_from_meeting,
    participants,
    posted_id,
    read_form,
    service_errors,
    to_create,
    to_update,
)
from specivo.web.meeting_pages_base import HEADERS, TIMEZONES, can_manage, default_zone, nav, render, save
from specivo.web.meeting_proposal_view import proposals_context
from specivo.web.meeting_selection import markers_context, selection_context
from specivo.web.meeting_view import date_tile, import_limits, passage_rows, plays, when
from specivo.web.pagination import LIST_PAGING, Paging, first_page, fixed_page_params
from specivo.web.speech_view import panel_context, speech_outcome, speech_panel

if TYPE_CHECKING:
    from specivo.models.meeting_series import MeetingSeries
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.meeting import MeetingOut

router = APIRouter(tags=["web-meetings"], include_in_schema=False)

_meetings = MeetingService()
_pages = MeetingPageService()
_links = MeetingLinkService()
_series_pages = MeetingSeriesPageService()
_choices = MeetingFormChoices()

#: The History tab's ``?page=``: a fixed page size, no size select.
HISTORY_PAGING = fixed_page_params(HISTORY_PAGE_SIZE)
#: The tabs of a meeting page, in order; the first is the default.
TABS = ("transcript", "summary", "links", "history")
_NOTICES = frozenset(
    {
        *("created", "saved", "linked", "unlinked", "imported", "reprobed", "reprobe_none"),
        *("purged", "undone", "undone_unplaced", "undone_hidden", "undone_purged"),
    }
)


def list_path(key: str) -> str:
    return f"/projects/{key}/meetings/"


def meeting_path(key: str, number: int) -> str:
    return f"/projects/{key}/meetings/{number}/"


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def _list_query(period: str, transcript: str, series: MeetingSeries | None, series_asked: bool) -> ListQuery:
    """The list's filters; a series asked for that the reader may not open lists nothing (``series_id`` 0)."""
    has = {"yes": True, "no": False}.get(transcript)
    series_id = series.id if series is not None else 0 if series_asked else None
    return ListQuery(period=period if period in PERIOD_DAYS else "", has_transcript=has, series_id=series_id)


def _filter_query(query: ListQuery, series_param: str) -> str:
    pairs = [("period", query.period)] if query.period else []
    if query.has_transcript is not None:
        pairs.append(("transcript", "yes" if query.has_transcript else "no"))
    if series_param:
        pairs.append(("series", series_param))
    return urlencode(pairs)


def _series_chip(project: Project, query: ListQuery, series: MeetingSeries | None, series_param: str) -> dict | None:
    """The Series filter's chip: the series' name, and the list without it; "Unknown series" for one hidden."""
    if query.series_id is None:
        return None
    rest = _filter_query(ListQuery(period=query.period, has_transcript=query.has_transcript), "")
    return {
        "value": series_param,
        "label": series.name if series is not None else _("Unknown series"),
        "clear_url": list_path(project.key) + (f"?{rest}" if rest else ""),
    }


def _list_rows(meetings: list[Meeting], user: User) -> list[dict[str, Any]]:
    return [{"meeting": m, "when": when(m, user.timezone), "tile": date_tile(m, user.timezone)} for m in meetings]


@router.get("/projects/{project_key}/meetings/", response_class=HTMLResponse)
async def meeting_list(
    request: Request,
    user: WebUser,
    project_key: str,
    paging: Paging = Depends(LIST_PAGING),
    period: str = Query("", max_length=8),
    transcript: str = Query("", max_length=8),
    series: str = Query("", max_length=12),
    notice: str = Query("", max_length=20),
    db: AsyncSession = READ_DB_SESSION,
) -> Response:
    """The project's meetings the reader may open: upcoming, then past (paged); ``series`` keeps one series'."""
    project = await readable_project(db, user, project_key)
    await require_access(db, user, project, request=request)
    chosen = await _series_pages.find(db, project, user, series)
    query = _list_query(period, transcript, chosen, bool(series.strip()))
    lists = await _pages.lists(
        db, project, user, query, now=utcnow(), past_offset=paging.offset, past_limit=paging.limit
    )
    return render(
        request,
        "pages/meetings/list.html",
        {
            **nav(user, project),
            "upcoming": _list_rows(lists.upcoming, user),
            "upcoming_total": lists.upcoming_total,
            "past": _list_rows(lists.past, user),
            "past_total": lists.past_total,
            "paging": paging,
            "query": query,
            "filter_query": _filter_query(query, series.strip() if query.series_id is not None else ""),
            "filtered": bool(query.period) or query.has_transcript is not None or query.series_id is not None,
            "series_chip": _series_chip(project, query, chosen, series.strip()),
            "periods": list(PERIOD_DAYS),
            "can_manage": await can_manage(db, user, project, request),
            "notice": notice if notice in _NOTICES else "",
            "zone": user.timezone or "UTC",
        },
    )


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------


async def _render_form(
    request: Request,
    db: AsyncSession,
    user: User,
    project: Project,
    form: MeetingForm,
    *,
    meeting: Meeting | None = None,
    errors: dict[str, str] | None = None,
) -> Response:
    chosen = await _choices.chosen(
        db, project, user, meeting, posted_id(form.fixed_version_id), posted_id(form.sprint_id)
    )
    action = (
        meeting_path(project.key, meeting.number) + "edit/" if meeting is not None else list_path(project.key) + "new/"
    )
    return render(
        request,
        "pages/meetings/form.html",
        {
            **nav(user, project),
            "meeting": meeting,
            "form": form,
            "errors": errors or {},
            "action": action,
            "chosen": chosen,
            "choices_query": f"?meeting={meeting.number}" if meeting is not None else "",
            "statuses": STATUSES,
            "visibilities": VISIBILITIES,
            "timezones": TIMEZONES,
        },
        status_code=422 if errors else 200,
    )


@router.get("/projects/{project_key}/meetings/new/", response_class=HTMLResponse)
async def meeting_new(
    request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """The form of a new meeting; its zone is the reader's."""
    await require_access(db, user, project, Permission.MANAGE_MEETINGS, request=request)
    return await _render_form(request, db, user, project, blank_form(await default_zone(db, user)))


async def _save[T](db: AsyncSession, write: Callable[[], Awaitable[T]]) -> T:
    return await save(db, write, service_errors)


@router.post("/projects/{project_key}/meetings/new/", response_model=None)
async def meeting_create(
    request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Create the meeting the form describes and open it; a form with errors comes back (422)."""
    await require_access(db, user, project, Permission.MANAGE_MEETINGS, request=request)
    form = read_form(await request.form())
    try:
        data = to_create(form)

        async def write() -> Meeting:
            await _choices.check(db, project, user, None, data.fixed_version_id, data.sprint_id)
            return await _meetings.create(db, project, data, user)

        meeting = await _save(db, write)
    except FormError as exc:
        return await _render_form(request, db, user, project, form, errors=exc.errors)
    return redirect_to(meeting_path(project.key, meeting.number) + "?notice=created", 303)


async def _participants_of(db: AsyncSession, project: Project, meeting: Meeting, user: User) -> MeetingOut:
    return (await _meetings.to_out(db, project, [meeting], user))[0]


@router.get("/projects/{project_key}/meetings/{number}/edit/", response_class=HTMLResponse)
async def meeting_edit(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """The form of an existing meeting, with its times in its own zone."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    out = await _participants_of(db, project, meeting, user)
    return await _render_form(request, db, user, project, form_from_meeting(meeting, out.participants), meeting=meeting)


@router.post("/projects/{project_key}/meetings/{number}/edit/", response_model=None)
async def meeting_update(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Save the form; a stale ``lock_version`` or an invalid field brings the form back with the values typed."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    out = await _participants_of(db, project, meeting, user)
    hidden = sum(1 for p in out.participants if p.user is not None and p.user.id is None)
    form = read_form(await request.form(), hidden_people=hidden)
    try:
        data, entries = to_update(form), participants(form)

        async def write() -> None:
            await _choices.check(db, project, user, meeting, data.fixed_version_id, data.sprint_id)
            await _meetings.update_with_participants(db, meeting, data, entries, user)

        await _save(db, write)
    except FormError as exc:
        # A rolled-back savepoint expires what it flushed: load the meeting again before showing it.
        await db.refresh(meeting)
        return await _render_form(request, db, user, project, form, meeting=meeting, errors=exc.errors)
    return redirect_to(meeting_path(project.key, number) + "?notice=saved", 303)


@dataclass(frozen=True, slots=True)
class _ChoiceAsk:
    """One page of the form's Version or Sprint suggestions: the text typed, the page, and the meeting edited."""

    q: str = ""
    offset: int = 0
    limit: int = 20
    meeting: int | None = None


def _choice_ask(
    q: str = Query("", max_length=100),
    offset: int = Query(0, ge=0, le=10_000),
    limit: int = Query(20, ge=1, le=MAX_PAGE),
    meeting: int | None = Query(None, ge=1, le=MAX_DB_INT),
) -> _ChoiceAsk:
    return _ChoiceAsk(q=q, offset=offset, limit=limit, meeting=meeting)


async def _form_meeting(
    request: Request, db: AsyncSession, user: User, project: Project, ask: _ChoiceAsk
) -> Meeting | None:
    """The meeting whose form asks (it may then keep its own version and sprint), checked like its form."""
    if ask.meeting is None:
        await require_access(db, user, project, Permission.MANAGE_MEETINGS, request=request)
        return None
    _project, meeting = await find_meeting(
        db, project.key, ask.meeting, user, Permission.MANAGE_MEETINGS, request=request
    )
    return meeting


def _choice_rows(rows: list[Choice]) -> JSONResponse:
    return JSONResponse([row.as_row() for row in rows], headers=HEADERS)


@router.get("/projects/{project_key}/meeting-form/versions/", response_model=None)
async def version_choices(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    ask: Annotated[_ChoiceAsk, Depends(_choice_ask)],
    db: AsyncSession = DB_SESSION,
) -> JSONResponse:
    """The Version field's suggestions: open versions the writer may see, shared ones too (kind ``choice``)."""
    meeting = await _form_meeting(request, db, user, project, ask)
    rows = await _choices.versions(db, project, user, meeting, query=ask.q, offset=ask.offset, limit=ask.limit)
    return _choice_rows(rows)


@router.get("/projects/{project_key}/meeting-form/sprints/", response_model=None)
async def sprint_choices(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    ask: Annotated[_ChoiceAsk, Depends(_choice_ask)],
    db: AsyncSession = DB_SESSION,
) -> JSONResponse:
    """The Sprint field's suggestions: the project's sprints that are not completed (kind ``choice``)."""
    meeting = await _form_meeting(request, db, user, project, ask)
    rows = await _choices.sprints(db, project, meeting, query=ask.q, offset=ask.offset, limit=ask.limit)
    return _choice_rows(rows)


# ---------------------------------------------------------------------------
# The meeting page
# ---------------------------------------------------------------------------


async def _version_name(db: AsyncSession, project: Project, user: User, version_id: int | None) -> str:
    if version_id is None:
        return ""
    version = await VersionService().get_visible(db, project, user, version_id)
    return version.name if version is not None else ""


async def _sprint_name(db: AsyncSession, project: Project, sprint_id: int | None) -> str:
    sprint = await db.get(Sprint, sprint_id) if sprint_id is not None else None
    return sprint.name if sprint is not None and sprint.project_id == project.id else ""


@dataclass(frozen=True, slots=True)
class _TabAsk:
    """What the reader asked of the open tab: the tab, a transcript search, the History tab's passage and page."""

    tab: str = "transcript"
    q: str = ""
    passage: int | None = None
    paging: Paging = first_page(HISTORY_PAGE_SIZE, (HISTORY_PAGE_SIZE,))
    speech: str = ""  # the outcome of a speech start sent without htmx (``?speech=``)


async def _tab_context(
    db: AsyncSession, meeting: Meeting, out: MeetingOut, user: User, ask: _TabAsk, manage: bool
) -> dict[str, Any]:
    """What the open tab needs: a transcript page (and the speakers review mode offers), or the history."""
    if ask.tab == "transcript" and meeting.transcript_status != TRANSCRIPT_NONE:
        page = await _pages.transcript_page(db, meeting, user, query=ask.q)
        speakers = await _pages.speaker_choices(db, meeting, user) if manage else []
        return {
            "transcript": page,
            "rows": passage_rows(page, out.media_offset_ms),
            "speakers": speakers,
            **await markers_context(db, meeting, user),
        }
    if ask.tab == "summary":
        return {
            **await markers_context(db, meeting, user),
            **await proposals_context(db, meeting, user, manage=manage),
        }
    if ask.tab == "history":
        revisions, total = await _pages.history(
            db, meeting, user, ask.passage, offset=ask.paging.offset, limit=ask.paging.limit
        )
        rows = history_rows(revisions, _("Someone"))
        purgeable = any(row.redaction_id and not row.purged and not row.undone for row in rows)
        return {
            "revisions": rows,
            "revisions_total": total,
            "history_passage": ask.passage,
            "history_paging": ask.paging,
            # What the pager's links keep besides the page: the tab and the passage filter.
            "history_query": urlencode([("tab", "history"), *([("passage", ask.passage)] if ask.passage else [])]),
            "can_purge": purgeable and manage and await conversations.can_see_redacted(db, user, meeting.project_id),
            "can_undo": purgeable and manage and conversations.can_undo_redaction(user),
            # For whoever may redact: the issues still holding copied words that a redaction hid.
            "quote_copies": await quote_copies.copies_of_redactions(db, meeting, user) if manage else None,
        }
    return {}


async def _series_context(db: AsyncSession, project: Project, meeting: Meeting, user: User) -> dict[str, Any]:
    """A meeting of a series the reader may open: its place in the series, and its agenda until it is held."""
    place = await _series_pages.place(db, project, meeting, user)
    if place is None:
        return {"series_place": None, "series_agenda": None}
    agenda = None
    if meeting.status == STATUS_SCHEDULED:
        agenda = await _series_pages.meeting_agenda(db, project, meeting, user)
    return {"series_place": place, "series_agenda": agenda}


async def _render_detail(
    request: Request,
    db: AsyncSession,
    user: User,
    project: Project,
    meeting: Meeting,
    *,
    ask: _TabAsk = _TabAsk(),
    notice: str = "",
    link_form: tuple[str, str] = ("", ""),
    status_code: int = 200,
) -> Response:
    """The meeting page; *link_form* is the Links tab's (error, value typed) after a refused attach."""
    out = await _participants_of(db, project, meeting, user)
    links = await _links.list_for_reader(db, meeting, user)
    manage = await can_manage(db, user, project, request)
    context = {
        **nav(user, project),
        **await _series_context(db, project, meeting, user),
        "meeting": meeting,
        "out": out,
        "when": when(meeting, user.timezone),
        "links": links,
        "tab": ask.tab,
        "tabs": TABS,
        "q": ask.q,
        "notice": notice if notice in _NOTICES else "",
        "link_error": link_form[0],
        "link_value": link_form[1],
        "can_manage": manage,
        # The Summary tab's count of open proposals; that tab's own context counts them as it lists them.
        "proposals_open": await open_count(db, meeting, user) if manage and ask.tab != "summary" else 0,
        # The speech panel: job status, Transcribe and Convert, a transcript waiting for an import.
        **panel_context(
            await speech_panel(
                db,
                user,
                project,
                meeting,
                meeting_path(project.key, meeting.number) + "speech/",
                manage=manage,
                **speech_outcome(ask.speech),
            )
        ),
        "can_reprobe": is_global_admin(user) and can_reprobe(meeting),
        "version_name": await _version_name(db, project, user, meeting.fixed_version_id),
        "sprint_name": await _sprint_name(db, project, meeting.sprint_id),
        "meeting_url": meeting_path(project.key, meeting.number),
        "transcript_url": meeting_path(project.key, meeting.number) + "transcript/",
        "has_player": plays(meeting),
        "media_api_url": f"/api/v1/projects/{project.key}/meetings/{meeting.number}/media/",
        "meeting_api_url": f"/api/v1/projects/{project.key}/meetings/{meeting.number}/",
        **import_limits(),
        **await _tab_context(db, meeting, out, user, ask, manage),
        **await selection_context(db, request, user, project, meeting, out, manage=manage),
    }
    return render(request, "pages/meetings/detail.html", context, status_code)


@router.get("/projects/{project_key}/meetings/{number}/", response_class=HTMLResponse)
async def meeting_detail(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    tab: str = Query("transcript", max_length=20),
    q: str = Query("", max_length=200),
    notice: str = Query("", max_length=20),
    passage: int | None = Query(None, gt=0, le=MAX_DB_INT),
    paging: Paging = Depends(HISTORY_PAGING),
) -> Response:
    """One meeting; a meeting the reader may not open is 404, like one that does not exist.

    ``page`` (the History tab's) is checked on every tab: a bad one is 422 wherever it is sent.
    """
    project, meeting = await find_meeting(db, project.key, number, user, request=request)
    ask = _TabAsk(
        tab=tab if tab in TABS else TABS[0],
        q=q.strip(),
        passage=passage,
        paging=paging,
        # A speech start sent without htmx comes back with its outcome (speech_view.speech_outcome).
        speech=request.query_params.get("speech", "")[:40],
    )
    return await _render_detail(request, db, user, project, meeting, ask=ask, notice=notice)


@router.post("/projects/{project_key}/meetings/{number}/links/", response_model=None)
async def meeting_link_add(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Attach the issue or page the form names (``ACME-12`` or ``wiki:ACME/slug``)."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    raw = (await request.form()).get("target")
    target = raw.strip() if isinstance(raw, str) else ""
    try:
        if not target:
            raise FormError({"target": _("Enter an issue key such as ACME-12, or a page as wiki:ACME/page-name.")})
        await _save(db, lambda: _links.add(db, meeting, target, user))
    except FormError as exc:
        error = next(iter(exc.errors.values()))
    except AppError as exc:
        if exc.status_code not in (403, 404):
            raise
        error = _("No issue or page with this key, or you may not attach it.")
    else:
        return redirect_to(meeting_path(project.key, number) + "?tab=links&notice=linked", 303)
    # The refusal may be the meeting's own (the reader lost it meanwhile): check it again before showing it.
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    await db.refresh(meeting)
    return await _render_detail(
        request, db, user, project, meeting, ask=_TabAsk(tab="links"), link_form=(error, target), status_code=422
    )


@router.post("/projects/{project_key}/meetings/{number}/links/{link_id}/delete/", response_model=None)
async def meeting_link_remove(
    request: Request,
    number: int,
    link_id: Annotated[int, Path(ge=1, le=MAX_DB_INT)],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Detach a link of the meeting."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    await _links.remove(db, meeting, link_id, user)
    return redirect_to(meeting_path(project.key, number) + "?tab=links&notice=unlinked", 303)
