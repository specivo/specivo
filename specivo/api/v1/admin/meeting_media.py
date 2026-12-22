"""Admin API: probe meeting recordings again whose metadata probe ended for good (``meeting_media_reprobe``).

- ``GET /admin/meeting-media/reprobe/``: how many recordings the bulk scope
  holds now (``failed: gave_up`` and every ``unavailable`` reason).
- ``POST /admin/meeting-media/reprobe/``: probe all of them again.
- ``POST /admin/meeting-media/{meeting_id}/reprobe/``: probe one meeting's
  recording again, in any final failed or unavailable state (``unreadable``
  and ``ffprobe_crashed`` included; a crashed one stays download only until
  a probe succeeds). 404 for an unknown meeting.

Instance administrators only (a project-limited key is refused, as on every
admin route). The answer says how many recordings were reset to pending
(``count``) and how many probes were queued at once (``queued``; the hourly
sweep queues the rest). Each request is audited
(``meeting_media_reprobe_requested``).
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.constants import MAX_DB_INT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.services.meeting_media_reprobe import ReprobeScope, count_bulk, request_reprobe

router = APIRouter(tags=["admin"])


class ReprobeCountOut(BaseModel):
    count: int = Field(description="Recordings the bulk probe again would take now")


class ReprobeOut(BaseModel):
    scope: Literal["all", "meeting"] = Field(description="all or meeting")
    count: int = Field(description="Recordings reset to pending")
    queued: int = Field(description="Probes queued at once; the hourly sweep queues the rest")


@router.get("/admin/meeting-media/reprobe/", response_model=ReprobeCountOut)
async def reprobe_candidates(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ReprobeCountOut:
    """How many recordings ``POST`` would probe again: ``failed: gave_up`` and every ``unavailable`` reason."""
    return ReprobeCountOut(count=await count_bulk(db))


@router.post("/admin/meeting-media/reprobe/", response_model=ReprobeOut)
async def reprobe_all(
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ReprobeOut:
    """Probe again every recording a fix can change (``failed: gave_up``, ``unavailable``); never other failures."""
    scope = ReprobeScope()
    result = await request_reprobe(db, scope, current_user, request)
    await db.commit()
    return ReprobeOut(scope=scope.name, count=result.count, queued=result.queued)


@router.post("/admin/meeting-media/{meeting_id}/reprobe/", response_model=ReprobeOut)
async def reprobe_meeting(
    request: Request,
    meeting_id: int = Path(ge=1, le=MAX_DB_INT),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ReprobeOut:
    """Probe again one meeting's recording in any final failed or unavailable state; ``count`` 0 when it is not."""
    meeting = await db.get(Meeting, meeting_id)
    if meeting is None:
        raise NotFoundError("Meeting not found")
    scope = ReprobeScope(meeting)
    result = await request_reprobe(db, scope, current_user, request)
    await db.commit()
    return ReprobeOut(scope=scope.name, count=result.count, queued=result.queued)
