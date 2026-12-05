"""htmx partial: the Context panel of an issue (a tab beside Graph) and of a wiki page (a sidebar block).

``GET /partials/projects/{project_key}/context/?ref=`` renders
``pages/_context_panel.html`` from :func:`specivo.services.context_panel.build_panel`:
the reader's context pack at the panel's budget, which "Show more" doubles
(``budget``). Loaded when the tab or block is first opened, never with the page.

A ref the reader may not open answers exactly like a missing one, and so does
a ref of another project than the one in the address. Accept and Dismiss in
the Suggested group post to the "Possibly related" endpoint
(``/partials/link-suggestions/``) with ``view=context``, which answers with
this panel again (:func:`render_panel`).
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.services.context_panel import PANEL_BUDGET, PANEL_SECTIONS
from specivo.web.deps import ProjectForReader, WebUser, get_templates

router = APIRouter(prefix="/partials", tags=["web-partials"], include_in_schema=False)

#: The ``view`` a suggestion decision posts from the panel, so the panel comes back.
VIEW_CONTEXT = "context"
_NOT_FOUND = "<p>Not found</p>"


async def render_panel(
    request: Request,
    db: AsyncSession,
    user: User,
    ref: str,
    *,
    budget: int = PANEL_BUDGET,
    project_key: str | None = None,
    focus: str | None = None,
    error: str | None = None,
    done: str | None = None,
) -> Response:
    """The panel of *ref* for *user*; 404 for a ref they may not open (or of another project than *project_key*)."""
    from specivo.core.exceptions import (
        AnonymousAccessDeniedError,
        NotFoundError,
        PermissionDeniedError,
        ValidationError,
    )
    from specivo.services.context_panel import build_panel

    try:
        panel = await build_panel(db, user, ref, budget=budget)
    except ValidationError as exc:
        if exc.field == "budget_tokens":
            return HTMLResponse("<p>Bad request</p>", status_code=400)
        return HTMLResponse(_NOT_FOUND, status_code=404)
    except NotFoundError, PermissionDeniedError, AnonymousAccessDeniedError:
        return HTMLResponse(_NOT_FOUND, status_code=404)
    if project_key is not None and panel.project != project_key:
        return HTMLResponse(_NOT_FOUND, status_code=404)
    return get_templates().TemplateResponse(
        request,
        "pages/_context_panel.html",
        context={
            "panel": panel,
            "focus": focus if focus in PANEL_SECTIONS else None,
            "error": error,
            "done": done,
        },
    )


@router.get("/projects/{project_key}/context/", response_class=HTMLResponse)
async def context_panel_partial(
    request: Request,
    project: ProjectForReader,
    user: WebUser,
    ref: str = Query("", max_length=512),
    budget: int = Query(PANEL_BUDGET),
    focus: str | None = Query(None, max_length=20),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The Context panel of the issue or wiki page *ref* in this project; *focus* names the section to focus."""
    return await render_panel(request, db, user, ref, budget=budget, project_key=project.key, focus=focus)
