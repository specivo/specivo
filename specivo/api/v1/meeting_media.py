"""Meeting media API: upload or replace a meeting's recording, and delete it keeping the transcript.

``POST /projects/{key}/meetings/{n}/media/`` takes ``multipart/form-data``
with the file in ``file`` and answers the meeting (201). The file must be
MP3, M4A/MP4, Ogg, WAV or WebM, told from its content (415
``media_type_not_allowed`` otherwise, whatever its name), and at most
``MEETING_MEDIA_MAX_SIZE_MB`` (413 ``media_too_large``). A second upload
replaces the first. The recording is played from ``media.url``, the
attachment download route, which serves HTTP range requests.

``DELETE /projects/{key}/meetings/{n}/media/`` deletes the file and answers
the meeting with ``media_deleted_at`` set; passages and their times stay.
404 when the meeting has no file.

``POST /projects/{key}/meetings/{n}/media/conversion/`` starts the
recording's conversion to an audio-only copy again from nothing (after it
failed, say). 409 ``media_already_converted`` when it has a copy, 409
``media_conversion_off`` while conversion is off.

All three need ``manage_meetings`` (403) on a meeting the caller may open (404),
like every meetings write; an agent's person must hold it too (403
``on_behalf_of_not_permitted``) and may open the meeting (404 otherwise,
audited). The upload checks all that before it reads the body, and again
under the meeting's lock once the file is in. See
``specivo.services.meeting_media_service``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.meeting import MeetingOut
from specivo.services import transcript_access
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_access import require_access
from specivo.services.meeting_link_service import MeetingLinkService
from specivo.services.meeting_media_service import MeetingMediaService
from specivo.services.meeting_media_upload import receive
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService
from specivo.services.transcript_service import release_connection

router = APIRouter(tags=["meetings"])
_projects = ProjectService()
_meetings = MeetingService()
_links = MeetingLinkService()
_media = MeetingMediaService()

_PATH = "/projects/{project_key}/meetings/{number}/media/"
_UPLOAD_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    }
}


async def _out(db: AsyncSession, project: Project, meeting: Meeting, user: User) -> MeetingOut:
    out = (await _meetings.to_out(db, project, [meeting], user))[0]
    out.links = await _links.list_for_reader(db, meeting, user)
    return out


@router.post(
    _PATH,
    response_model=MeetingOut,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_UPLOAD_BODY,
    responses={413: {"description": "media_too_large"}, 415: {"description": "media_type_not_allowed"}},
)
async def upload_media(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    """Upload the meeting's recording, replacing the one it has; see the module docstring."""
    project, meeting = await transcript_access.authorize(db, project_key, number, current_user, request)
    await release_connection(db)  # no pooled connection is held while the body arrives
    received = await receive(request, AttachmentService.upload_dir())
    try:
        meeting = await _media.store(db, meeting, current_user, received, request)
        # Committed here, not after the response: until then the file is only ours to remove.
        await db.commit()
    except BaseException:
        # Nothing was committed, so the file is nobody's, whether a row took it over or not.
        received.discard()
        raise
    return await _out(db, project, meeting, current_user)


@router.delete(_PATH, response_model=MeetingOut)
async def delete_media(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    """Delete the meeting's recording; the transcript and its times stay."""
    project = await _projects.get_by_key(db, project_key.upper())
    await _projects.require_project_access(db, project, current_user)
    await require_access(db, current_user, project, request=request)
    meeting = await _meetings.get_for_reader(db, project, number, current_user, write=Permission.MANAGE_MEETINGS)
    await require_access(db, current_user, project, Permission.MANAGE_MEETINGS, request=request)
    meeting = await _media.delete(db, meeting, current_user)
    return await _out(db, project, meeting, current_user)


@router.post(
    _PATH + "conversion/",
    response_model=MeetingOut,
    responses={409: {"description": "media_already_converted or media_conversion_off"}},
)
async def retry_media_conversion(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    """Start the recording's conversion again; ``media.conversion_status`` is ``pending`` in the answer."""
    project = await _projects.get_by_key(db, project_key.upper())
    await _projects.require_project_access(db, project, current_user)
    await require_access(db, current_user, project, request=request)
    meeting = await _meetings.get_for_reader(db, project, number, current_user, write=Permission.MANAGE_MEETINGS)
    await require_access(db, current_user, project, Permission.MANAGE_MEETINGS, request=request)
    meeting = await _media.retry_conversion(db, meeting, current_user)
    return await _out(db, project, meeting, current_user)
