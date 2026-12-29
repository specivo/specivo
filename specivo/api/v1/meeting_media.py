"""Meeting media API: upload or replace a meeting's recording, and delete it keeping the transcript.

``POST /projects/{key}/meetings/{n}/media/`` takes ``multipart/form-data``
with the file in ``file`` and answers the meeting (201). The file must be
MP3, M4A/MP4, Ogg, WAV or WebM, told from its content (415
``media_type_not_allowed`` otherwise, whatever its name), and at most
``MEETING_MEDIA_MAX_SIZE_MB`` (413 ``media_too_large``). A second upload
replaces the first. Beyond one file (``specivo.services.meeting_media_limits``):
413 ``media_quota_exceeded`` past the project's recordings quota, 429
``media_uploads_busy`` (with ``Retry-After``) past the caller's concurrent
uploads or the instance's, 507 ``insufficient_storage`` when the attachments volume would keep
less than its free-space reserve.

``GET /projects/{key}/meetings/{n}/media/stream/`` (``media.url``) plays the
recording inline, with HTTP range requests (206, 416); ``GET
.../media/download/`` (``media.download_url``) sends the same file as a
download. Both are for anyone who may open the meeting, answer ``HEAD``
too, and answer 404 for a meeting without a recording, as for one the
caller may not open. Audited: ``meeting_media_played`` once per caller,
recording, address and hour; ``meeting_media_downloaded`` once per download
(the request whose answer carries the file's first byte). The generic attachment routes
never serve a recording. See ``specivo.services.meeting_media_files``.
A recording whose probe crashed ffprobe (``media.download_only``) is never
played: the stream answers 409 ``media_download_only`` (a ``Range`` request
too), and the download sends it as ``application/octet-stream``.
A ``GET`` of either holds one of the caller's stream slots until its body
ends (``MEETING_MEDIA_MAX_STREAMS_PER_USER``; an agent counts for its
person): one more is 429 ``media_streams_busy`` with ``Retry-After: 5``,
with no audit row.

``DELETE /projects/{key}/meetings/{n}/media/`` deletes the file and answers
the meeting with ``media_deleted_at`` set; passages and their times stay.
404 when the meeting has no file.

Both need ``manage_meetings`` (403) on a meeting the caller may open (404),
like every meetings write; an agent's person must hold it too (403
``on_behalf_of_not_permitted``) and may open the meeting (404 otherwise,
audited). The upload checks all that before it reads the body, and again
under the meeting's lock once the file is in, credentials included: a
session revoked or an API key refused meanwhile gets the status and code
the request start gives (401; 403 for a key's IP allowlist and the SSO key
policy) (``specivo.services.request_credentials``). See
``specivo.services.meeting_media_service``.

Every answer to an upload but a stored one (any status outside 2xx: refusals,
and the redirect of the path without its slash) carries ``Connection:
close``, so the server does not read the rest of a body it will not take
(``specivo.core.close_on_refusal``, matched by :func:`upload_path`).
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.file_responses import NO_STORE_FILE_HEADERS, HardenedFileResponse
from specivo.conversations.api import release_connection
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.meeting import MeetingOut
from specivo.services import meeting_media_files, meeting_media_limits, transcript_access
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_access import meeting_not_found
from specivo.services.meeting_link_service import MeetingLinkService
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_media_service import MeetingMediaService, refuse_replacing_held
from specivo.services.meeting_media_upload import receive
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission

router = APIRouter(tags=["meetings"])
_meetings = MeetingService()
_links = MeetingLinkService()
_media = MeetingMediaService()

# ``:int``: only digits reach these routes, as the nginx locations for them match (a ``+1`` or ``1.0`` that
# Pydantic would read as 1 is a 404 here, never served around those locations).
_PATH = "/projects/{project_key}/meetings/{number:int}/media/"


def upload_path(prefix: str) -> re.Pattern[str]:
    """The upload route's paths under ``prefix`` (the base path and the API router's prefix).

    The same shape as the route and as its nginx location: digits only for the number, and the
    slash before the end optional (a request without it is redirected, not served). Match it
    with ``fullmatch``: the router's ``$`` also takes a trailing newline, but paths with control
    characters are refused before any matcher (``specivo.core.path_guard``).
    """
    return re.compile(re.escape(prefix) + r"/projects/[^/]+/meetings/[0-9]+/media/?")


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
    responses={
        409: {"description": "conversation_on_hold or conflict: the recording the meeting has is kept"},
        413: {"description": "media_too_large, or media_quota_exceeded (the project's recordings quota)"},
        415: {"description": "media_type_not_allowed"},
        429: {"description": "media_uploads_busy: the caller, or the instance, runs as many media uploads as allowed"},
        507: {"description": "insufficient_storage: the attachments volume is short of free space"},
    },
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
    await refuse_replacing_held(db, meeting, current_user)
    upload_dir = AttachmentService.upload_dir()
    # Free space, the caller's and the instance's upload slots (held until the commit) and the quota, before the body.
    async with meeting_media_limits.admit(db, meeting, current_user, request, upload_dir) as admission:
        await release_connection(db)  # no pooled connection is held while the body arrives
        received = await receive(request, upload_dir, room=admission.room)
        try:
            meeting = await _media.store(db, meeting, current_user, received, request)
            # Committed here, not after the response: until then the file is only ours to remove.
            await db.commit()
        except BaseException:
            # Nothing was committed, so the file is nobody's, whether a row took it over or not.
            received.discard()
            raise
    return await _out(db, project, meeting, current_user)


@router.delete(
    _PATH,
    response_model=MeetingOut,
    responses={409: {"description": "conversation_on_hold or conflict: the recording is kept"}},
)
async def delete_media(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MeetingOut:
    """Delete the meeting's recording; the transcript and its times stay."""
    project, meeting = await find_meeting(
        db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request=request
    )
    meeting = await _media.delete(db, meeting, current_user)
    return await _out(db, project, meeting, current_user)


_FILE_RESPONSES: dict[int | str, dict[str, object]] = {
    206: {"description": "The range asked for"},
    404: {"description": "No such meeting, or no recording, for the caller"},
    416: {"description": "The range is outside the file"},
    429: {"description": "media_streams_busy: the caller has as many recordings open as allowed"},
}


def _fetch(request: Request) -> meeting_media_files.Fetch:
    return meeting_media_files.Fetch(
        head=request.method == "HEAD", range=request.headers.get("range"), if_range=request.headers.get("if-range")
    )


def _send(served: meeting_media_files.ServedFile) -> FileResponse:
    return HardenedFileResponse(
        path=served.path,
        missing=meeting_not_found(),
        headers=NO_STORE_FILE_HEADERS,
        media_type=served.content_type,
        filename=served.filename,
        content_disposition_type=served.disposition,
        hold=served.hold,
    )


_STREAM_RESPONSES: dict[int | str, dict[str, object]] = {
    **_FILE_RESPONSES,
    409: {"description": "media_download_only: the recording is only downloaded (its probe crashed ffprobe)"},
}


@router.get(_PATH + "stream/", response_class=FileResponse, responses=_STREAM_RESPONSES)
@router.head(_PATH + "stream/", include_in_schema=False)
async def stream_media(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> FileResponse:
    """Play the meeting's recording, inline, with range requests; see the module docstring."""
    served = await meeting_media_files.stream(db, project_key, number, current_user, request, _fetch(request))
    return _send(served)


@router.get(_PATH + "download/", response_class=FileResponse, responses=_FILE_RESPONSES)
@router.head(_PATH + "download/", include_in_schema=False)
async def download_media(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> FileResponse:
    """Download the meeting's recording; see the module docstring."""
    served = await meeting_media_files.download(db, project_key, number, current_user, request, _fetch(request))
    return _send(served)
