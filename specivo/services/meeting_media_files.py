"""Serving a meeting's recording on its own routes, and their audit rows.

``GET /projects/{key}/meetings/{n}/media/stream/`` plays the recording,
inline, with range requests; ``GET .../media/download/`` sends the same file
as a download. Both are for everyone who may open the meeting. Which file,
and for whom, is decided by ``meeting_media_access.media_file`` alone; this
module finds the meeting, finds the file and writes the audit rows. The
routes build the response (``specivo.api.file_responses``).

The meeting is found as every meetings read finds it
(``meeting_lookup.find_meeting``): the module and ``view_meetings`` (404),
then a meeting the reader may open (404; for an agent acting for a person,
both may). An agent's 404 that only its person caused is audited
(``on_behalf_of_refused`` with ``view_meetings``; section 7, rule 8 of the
meetings design). The file is then found in one query, by the meeting's
recording id and only as an attachment of this meeting. A meeting without a
recording, a file that is not the meeting's, and a file missing on disk are
all the same 404 as a meeting that does not exist.

Audit, ids only (never the file name), only for a ``GET`` (``HEAD`` sends no
file):

- ``meeting_media_played``: one row per caller (user and API key; ``-`` for
  a browser session, so a key counts apart from its owner's session),
  recording, client address (``rate_limit_subject``: an IPv6 /64 is one)
  and UTC hour. A player fetches a recording in many range requests, so
  the rows go through the shared audit throttle (``audit_throttle``) with
  :data:`PLAYED_POLICY`: the requests left out are not counted. A second
  address in the same hour is a row of its own, so playing from somewhere
  else leaves a trace.

  While Valkey cannot be asked, the throttle cannot tell repeats apart. A
  request that reads from the first byte (no ``Range``, or one starting at
  0: how every playback starts) is then written all the same
  (:data:`PLAYED_START_POLICY`); any other range request (a seek, the next
  chunk) is left out (:data:`PLAYED_POLICY` does not fail open). So an
  outage gives about one row per playback start, never one per range.
- ``meeting_media_downloaded``: one row per download, not throttled. A
  download manager or a resumed download sends several range requests; only
  the request that reads from the first byte is counted, so a download is a
  row however it is split. A client that never asks for the first byte
  writes no download row; it still gets the generic ``api_request`` row an
  API key's requests get.

Both are besides the generic ``api_request`` / ``api_key_used`` rows an API
key's requests get anyway. A row is written for the request, before the
answer is known: a range outside the file (416) still counts.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import anyio
from sqlalchemy import select

from specivo.core.client_ip import rate_limit_subject
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.services import acting_principal, audit_throttle
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_access import meeting_not_found
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_media_access import media_file
from specivo.services.meeting_media_types import served_as
from specivo.services.meeting_service import principal_details
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService, current_request_info

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User

_attachments = AttachmentService()
_audit = SecurityAuditService()

#: ``meeting_media_played``: one row per key and hour; the range requests between are not counted, and
#: while Valkey is down a request that does not start a playback is left out.
PLAYED_POLICY = audit_throttle.Policy(window=3600, count=False, fail_open=False)
#: The same key for a request that starts a playback: written while Valkey is down.
PLAYED_START_POLICY = audit_throttle.Policy(window=3600, count=False)

Disposition = Literal["inline", "attachment"]


@dataclass(frozen=True)
class Fetch:
    """What the audit needs of a request for a recording."""

    #: ``HEAD``: no file is sent, nothing is audited.
    head: bool
    #: Whether it reads from the first byte (``file_responses.starts_at_zero``).
    from_start: bool


@dataclass(frozen=True)
class ServedFile:
    """A recording file to send: where it is, how it is sent, and which attachment it is."""

    path: Path
    content_type: str
    filename: str
    disposition: Disposition
    attachment_id: int


async def stream(
    session: AsyncSession, project_key: str, number: int, user: User, request: Request, fetch: Fetch
) -> ServedFile:
    """The meeting's recording to play, for *user*; 404 when there is none they may play. Audited, throttled."""
    meeting = await _meeting(session, project_key, number, user, request)
    served = await _file(session, user, meeting, download=False)
    if not fetch.head:
        await _audit_played(session, meeting, user, served.attachment_id, from_start=fetch.from_start)
    return served


async def download(
    session: AsyncSession, project_key: str, number: int, user: User, request: Request, fetch: Fetch
) -> ServedFile:
    """The meeting's recording as a download, for *user*; 404 when there is none. Audited once per download."""
    meeting = await _meeting(session, project_key, number, user, request)
    served = await _file(session, user, meeting, download=True)
    if fetch.from_start and not fetch.head:
        await _audit.log_event(
            session,
            AuditEvent.MEETING_MEDIA_DOWNLOADED,
            user_id=user.id,
            resource_type="meeting",
            resource_id=meeting.id,
            project_id=meeting.project_id,
            details=_details(meeting, user, served.attachment_id),
            request=request,
        )
    return served


async def _meeting(session: AsyncSession, project_key: str, number: int, user: User, request: Request) -> Meeting:
    _, meeting = await find_meeting(session, project_key, number, user, request=request, audit_reads=True)
    return meeting


async def _file(session: AsyncSession, user: User, meeting: Meeting, *, download: bool) -> ServedFile:
    """The meeting's recording on disk; the meeting's 404 for anything that is not there to serve."""
    attachment_id = meeting.media_attachment_id
    chosen = None if attachment_id is None else await media_file(session, user, meeting, attachment_id)
    if chosen is None:
        raise meeting_not_found()
    attachment = await session.scalar(
        select(Attachment).where(
            Attachment.id == chosen.attachment_id,
            Attachment.container_type == MEETING_CONTAINER,
            Attachment.container_id == meeting.id,
        )
    )
    if attachment is None:
        raise meeting_not_found()
    path = _attachments.stored_path(attachment)
    if not await anyio.to_thread.run_sync(path.is_file):
        raise meeting_not_found()
    content_type, kind = served_as(MEETING_CONTAINER, attachment.content_type or "application/octet-stream")
    disposition: Disposition = "inline" if kind == "inline" and not download else "attachment"
    return ServedFile(path, content_type, attachment.filename, disposition, attachment.id)


def _details(meeting: Meeting, user: User, attachment_id: int) -> dict[str, Any]:
    principal = acting_principal.principal_for(user.id)
    return {
        "number": meeting.number,
        "attachment_id": attachment_id,
        "api_key_id": principal.api_key_id if principal is not None else None,
        **principal_details(user),
    }


def played_key(user_id: int, api_key_id: int | None, attachment_id: int, ip: str | None) -> str:
    """The throttle key of a playback: user, API key (``-``: a browser session), file, address group, UTC hour."""
    hour = utcnow().strftime("%Y%m%d%H")
    subject = rate_limit_subject(ip) if ip else "-"
    return f"{AuditEvent.MEETING_MEDIA_PLAYED}:{user_id}:{api_key_id or '-'}:{attachment_id}:{subject}:{hour}"


async def _audit_played(
    session: AsyncSession, meeting: Meeting, user: User, attachment_id: int, *, from_start: bool
) -> None:
    details = _details(meeting, user, attachment_id)
    await audit_throttle.write(
        session,
        played_key(user.id, details["api_key_id"], attachment_id, current_request_info()["ip_address"]),
        AuditEvent.MEETING_MEDIA_PLAYED,
        policy=PLAYED_START_POLICY if from_start else PLAYED_POLICY,
        user_id=user.id,
        resource_type="meeting",
        resource_id=meeting.id,
        project_id=meeting.project_id,
        details=details,
    )
