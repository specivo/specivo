"""htmx partial: the evidence trail of an agent's write, under its "How this was written" disclosure.

``GET /partials/evidence-trail/?ref=ACME-12%233`` (``version`` for a wiki page)
renders ``pages/_evidence_trail.html`` from
:func:`specivo.services.evidence_trail.read`. Loaded when the disclosure is
first opened, never with the page. A ref the reader may not open, a write with
no trail and a trail the reader may not see all answer the same short 404, so
the panel tells nothing the page did not.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import (
    AnonymousAccessDeniedError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from specivo.services import evidence_trail
from specivo.web.deps import WebUser, get_templates

router = APIRouter(prefix="/partials", tags=["web-partials"], include_in_schema=False)

_NOT_FOUND = "<p>Not found</p>"


@router.get("/evidence-trail/", response_class=HTMLResponse)
async def evidence_trail_partial(
    request: Request,
    user: WebUser,
    ref: str = Query("", max_length=512),
    version: int | None = Query(None, ge=1, le=2_147_483_647),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The trail of the write *ref* names, for the signed-in reader."""
    try:
        write = await evidence_trail.open_trail(db, user, ref, version)
    except NotFoundError, PermissionDeniedError, AnonymousAccessDeniedError, ValidationError:
        return HTMLResponse(_NOT_FOUND, status_code=404)
    trail = await evidence_trail.read(db, user, write)
    return get_templates().TemplateResponse(
        request, "pages/_evidence_trail.html", context={"trail": trail, "user": user}
    )
