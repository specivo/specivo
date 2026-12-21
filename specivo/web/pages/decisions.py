"""Decision log pages: a project's decisions, one decision, and the form that records or edits one.

- ``/projects/{key}/decisions/``: the decisions, newest number first, with
  filters for status (default "Current": proposed and accepted, so
  superseded and rejected ones are hidden), period, decider and text. A reader
  who may record decisions also gets "Record as decision" rows for
  ``decided_in`` links and extracted ``decision`` concepts with no record
  (``decision_candidates``).
- ``/projects/{key}/decisions/new/``: the form, prefilled from the address
  (``source``, ``title``, ``status``, ``supersedes``, ``relates``) by
  "Record decision" on issues, comments and wiki pages.
- ``/projects/{key}/decisions/{number}/``: the decision: statement and
  rationale as Markdown, status, date, deciders, where it was decided (only
  when the reader may open it), what it supersedes and what superseded it,
  its links with who added them, who recorded and accepted it, and its
  history.
- ``/projects/{key}/decisions/{number}/edit/``: the edit form.

The writes are :mod:`specivo.web.pages.decision_actions`; what both share is
:mod:`specivo.web.pages.decision_page_parts`. Access is the REST
API's (``decision_access``): reading needs ``view_issues`` or ``view_wiki``,
else the project's 404; writing needs ``manage_decisions``, and without it no
write control is shown. Signed-out visitors go to the login page. Every
answer is ``private, no-store``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response

from specivo.core.database import DB_SESSION
from specivo.services import decision_access, decision_candidates, decision_forms, decision_pages, search_impressions
from specivo.services.decision_views import decisions_out
from specivo.web.deps import ProjectForReader, WebUser
from specivo.web.pages.decision_page_parts import (
    Number,
    decision_for,
    editing,
    form_context,
    list_path,
    nav,
    page_context,
    readable,
    render,
)
from specivo.web.pagination import LIST_PAGING, Paging

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["web-decisions"], include_in_schema=False)


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


@router.get("/projects/{project_key}/decisions/", response_class=HTMLResponse)
async def decision_list(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    status: str = Query("current", max_length=20),
    period: str = Query("", max_length=10),
    decider: str = Query("", max_length=255),
    q: str = Query("", max_length=500),
    notice: str = Query("", max_length=20),
    paging: Paging = Depends(LIST_PAGING),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The project's decisions (see the module docstring)."""
    await readable(db, user, project)
    # The decider field's typed text (no suggestion picked) comes as ``decider_text``.
    typed = request.query_params.get("decider_text", "")
    query = decision_pages.make_query(status, period, decider or typed, q)
    page = await decision_pages.list_page(db, user, project, query, offset=paging.offset, limit=paging.limit)
    can_manage = await decision_access.can_manage(db, user, project.id)
    pairs = query.pairs()
    context = {
        **nav(user, project),
        "query": query,
        "page": page,
        "paging": paging,
        "query_string": urlencode(pairs),
        "base_url": list_path(project.key),
        "clear_decider_url": list_path(project.key) + "?" + urlencode([p for p in pairs if p[0] != "decider"]),
        "status_filter_labels": decision_pages.status_filter_labels(),
        "period_labels": decision_pages.period_labels(),
        "can_manage": can_manage,
        "candidates": await decision_candidates.candidates(db, user, project) if can_manage else [],
        "notice": notice,
    }
    return render(request, "pages/decisions/list.html", context)


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------


@router.get("/projects/{project_key}/decisions/new/", response_class=HTMLResponse)
async def decision_new(request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION):
    """The form for a new decision (``manage_decisions``), prefilled from the address."""
    await readable(db, user, project)
    await decision_access.require_manage(db, user, project)
    form = decision_forms.prefill(dict(request.query_params))
    return render(request, "pages/decisions/form.html", await form_context(db, user, project, form, {}))


# ---------------------------------------------------------------------------
# One decision
# ---------------------------------------------------------------------------


@router.get("/projects/{project_key}/decisions/{number}/", response_class=HTMLResponse)
async def decision_show(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    number: Number,
    notice: str = Query("", max_length=20),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One decision, as the reader may see it."""
    decision = await decision_for(db, user, project, number)
    await search_impressions.record_open(
        db,
        user,
        request.query_params.get("sid"),
        request.query_params.get("sr"),
        refs=(f"decision:{decision.id}",),
    )
    context = await page_context(db, user, project, decision, notice=notice)
    return render(request, "pages/decisions/decision.html", context)


@router.get("/projects/{project_key}/decisions/{number}/edit/", response_class=HTMLResponse)
async def decision_edit_form(
    request: Request, user: WebUser, project: ProjectForReader, number: Number, db: AsyncSession = DB_SESSION
) -> Response:
    """The edit form (``manage_decisions``)."""
    decision = await decision_for(db, user, project, number)
    await decision_access.require_manage(db, user, project)
    out = (await decisions_out(db, user, [decision]))[0]
    extra = await editing(db, user, decision, out)
    context = await form_context(db, user, project, decision_forms.form_of(out), {}, **extra)
    return render(request, "pages/decisions/form.html", context)
