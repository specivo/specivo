"""Web forms to probe meeting recordings again whose metadata probe ended for good (``meeting_media_reprobe``).

- ``POST /admin/meeting-media/reprobe/``: the **Probe again** button of the
  admin dashboard's Media metadata card, for every recording a fix can change
  (``failed: gave_up``, every ``unavailable`` reason). Back to the dashboard
  with how many were reset and queued (:func:`media_card_context` reads it).
- ``POST /projects/{key}/meetings/{n}/media/reprobe/``: the meeting page's
  **Probe again**, for that meeting's recording in any final failed or
  unavailable state.

Instance administrators only, signed in (CSRF-checked like every form);
anyone else gets 403 before the meeting is looked up. Audited by the service.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_DB_INT
from specivo.core.database import DB_SESSION
from specivo.core.utils import utcnow
from specivo.models.user import User
from specivo.services.api_key_scope import is_global_admin
from specivo.services.media_tools_status import media_tools_status
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_media_probe import recent_rejections, rejection_alarm
from specivo.services.meeting_media_reprobe import ReprobeScope, count_bulk, request_reprobe
from specivo.web.deps import ProjectForReader, WebUser, redirect_to
from specivo.web.pages.admin import require_admin

router = APIRouter(tags=["web-admin"], include_in_schema=False)


def _count_param(request: Request, name: str) -> int | None:
    """A non-negative count from the query string, or None when it is missing or not one."""
    raw = request.query_params.get(name, "")
    if not raw.isdigit() or len(raw) > len(str(MAX_DB_INT)):
        return None
    return int(raw)


async def media_card_context(db: AsyncSession, request: Request) -> dict[str, Any]:
    """What the dashboard's Media metadata card shows, with the result of a "probe again" just done."""
    rejections = await recent_rejections(db, utcnow())
    return {
        "media_tools": await media_tools_status(),
        "media_rejections": rejections,
        "media_rejection_alarm": rejection_alarm(rejections),
        "media_reprobe_count": await count_bulk(db),
        "media_reprobed": _count_param(request, "reprobed"),
        "media_reprobe_queued": _count_param(request, "queued"),
    }


@router.post("/admin/meeting-media/reprobe/", response_model=None)
async def admin_reprobe_all(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> RedirectResponse:
    """Probe again every recording in the bulk scope; back to the dashboard with the counts."""
    result = await request_reprobe(db, ReprobeScope(), user, request)
    await db.commit()
    return redirect_to(f"/admin/?reprobed={result.count}&queued={result.queued}", status_code=303)


@router.post("/projects/{project_key}/meetings/{number}/media/reprobe/", response_model=None)
async def meeting_reprobe(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> RedirectResponse:
    """Probe the meeting's recording again (instance administrators); back to the meeting with a notice."""
    if not is_global_admin(user):
        raise HTTPException(status_code=403, detail="Admin access required")
    if number < 1 or number > MAX_DB_INT:
        raise HTTPException(status_code=404, detail="Meeting not found")
    project, meeting = await find_meeting(db, project.key, number, user, request=request)
    result = await request_reprobe(db, ReprobeScope(meeting), user, request)
    await db.commit()
    notice = "reprobed" if result.count else "reprobe_none"
    return redirect_to(f"/projects/{project.key}/meetings/{number}/?notice={notice}", status_code=303)
