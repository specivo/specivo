"""A meeting's media file as stored: the attachment row it points at, how it is shown, how it goes.

The low-level half of meeting media, used by ``meeting_service`` (the
response, deleting a meeting) and ``meeting_media_service`` (upload, delete,
retention), so neither imports the other.

The file is an ``attachments`` row with ``container_type = 'Meeting'`` and
``container_id`` the meeting's id, referenced by
``meetings.media_attachment_id``. Storage, hashing and the removal of the file
after the commit are the attachment service's. It is served only by the
meeting's own routes (:func:`stream_url`, :func:`download_url`; see
``meeting_media_files``), never by the generic attachment routes, and is
never in a project's attachment lists or the search index (both take issue,
comment and wiki page files only).

Technical metadata read from the file (duration, codecs; ffprobe, in a task
queued from ``meeting_media_service.media_stored``, see ``meeting_media_probe``)
is in the ``media_probe_*`` columns of the meeting and in
:class:`~specivo.schemas.meeting.MeetingMediaOut`, with the checks of
``meeting_media_checks``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.app_url import prefixed
from specivo.core.constants import (
    MEETING_MEDIA_RETENTION_MAX_DAYS,
    MEETING_MEDIA_RETENTION_SETTING,
    MEETING_MEDIA_SUBDIR,
)
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.schemas.meeting import MeetingMediaOut
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_media_checks import media_checks, probe_error, stored_probe, transcript_ends
from specivo.services.meeting_media_probe import clear as clear_probe
from specivo.services.meeting_media_types import EXTENSIONS

if TYPE_CHECKING:
    from specivo.services.meeting_media_upload import ReceivedMedia

CONTAINER = MEETING_CONTAINER
#: Files of uploads still arriving (``meeting_media_upload``).
PART_GLOB = ".media-*.part"

_attachments = AttachmentService()


def retention_days(settings: dict[str, Any] | None) -> int:
    """The project's media retention in days (``meeting_media_retention_days``); 0 (keep) when unset or unusable."""
    raw = (settings or {}).get(MEETING_MEDIA_RETENTION_SETTING)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return 0
    return min(raw, MEETING_MEDIA_RETENTION_MAX_DAYS)


def stream_url(project_key: str, number: int) -> str:
    """Where a meeting's recording is played from (``GET``, range requests), under the instance's URL prefix."""
    return prefixed(f"/api/v1/projects/{project_key}/meetings/{number}/media/stream/")


def download_url(project_key: str, number: int) -> str:
    """Where a meeting's recording is downloaded from (``GET``, as an attachment), under the URL prefix."""
    return prefixed(f"/api/v1/projects/{project_key}/meetings/{number}/media/download/")


async def media_out(session: AsyncSession, project_key: str, meetings: Iterable[Meeting]) -> dict[int, MeetingMediaOut]:
    """The media file of each of *meetings* that has one, with its metadata and checks, by meeting id; two queries."""
    holding = {m.media_attachment_id: m for m in meetings if m.media_attachment_id is not None}
    if not holding:
        return {}
    rows = await session.execute(
        select(
            Attachment.id, Attachment.filename, Attachment.content_type, Attachment.filesize, Attachment.created_at
        ).where(Attachment.id.in_(sorted(holding)))
    )
    ends = await transcript_ends(session, (m.id for m in holding.values()))
    out: dict[int, MeetingMediaOut] = {}
    for row in rows:
        meeting = holding[row.id]
        checks = media_checks(meeting, ends.get(meeting.id))
        out[meeting.id] = MeetingMediaOut(
            attachment_id=row.id,
            url=None if checks.download_only else stream_url(project_key, meeting.number),
            download_url=download_url(project_key, meeting.number),
            filename=row.filename,
            content_type=row.content_type or "application/octet-stream",
            filesize=row.filesize,
            uploaded_at=row.created_at,
            probe_status=meeting.media_probe_status,
            probe_error=probe_error(meeting),
            duration_ms=meeting.media_duration_ms,
            playable="no" if checks.download_only else meeting.media_playable or "unknown",
            unplayable_reason=checks.unplayable_reason,
            download_only=checks.download_only,
            probe=stored_probe(meeting),
            warnings=checks.warnings,
            suggested_starts_at=checks.suggested_starts_at,
        )
    return out


async def adopt_file(session: AsyncSession, meeting: Meeting, received: ReceivedMedia, author: User) -> Attachment:
    """Make *received* an attachment of *meeting* by renaming it into place in the attachments directory.

    The upload route checked the type and size and hashed the bytes as they
    arrived: the file is moved, never copied or read again, into the
    ``meeting-media`` subdirectory (the only one the isolated media worker
    sees), and gets the extension of its sniffed type (never the client's). No issue history is
    recorded and the name is not made unique in the project. ``received.path``
    follows the file, so the caller can still remove it if the transaction
    does not commit.
    """
    disk_filename = f"{MEETING_MEDIA_SUBDIR}/{uuid.uuid4()}{EXTENSIONS.get(received.content_type, '')}"
    target = AttachmentService.upload_dir() / disk_filename
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(received.path, target)
    # Upload time, not the time the bytes were first written: the nightly file
    # sweep only looks at files older than a day.
    os.utime(target)
    received.path = target
    attachment = Attachment(
        container_type=CONTAINER,
        container_id=meeting.id,
        filename=received.filename,
        disk_filename=disk_filename,
        content_type=received.content_type,
        filesize=received.filesize,
        author_id=author.id,
        content_hash=received.sha256,
    )
    session.add(attachment)
    await session.flush()
    return attachment


async def remove_media_file(session: AsyncSession, meeting: Meeting, actor: User | None) -> bool:
    """Detach and delete the meeting's media file, if it has one; whether there was one.

    The row goes now, the file once the transaction commits (a rollback keeps
    both). The meeting is not otherwise changed: callers that keep the
    meeting record the deletion with :func:`mark_deleted`.
    """
    attachment_id = meeting.media_attachment_id
    await remove_kept_original(session, meeting, actor)
    if attachment_id is None:
        return False
    meeting.media_attachment_id = None
    await session.flush()
    attachment = await session.get(Attachment, attachment_id)
    if attachment is not None:
        await _attachments.delete(session, attachment, user=actor)
    return True


async def remove_kept_original(session: AsyncSession, meeting: Meeting, actor: User | None) -> bool:
    """Delete the original recording kept next to a playback copy, if there is one (it goes with the recording)."""
    attachment_id = meeting.media_original_attachment_id
    if attachment_id is None:
        return False
    meeting.media_original_attachment_id = None
    await session.flush()
    attachment = await session.get(Attachment, attachment_id)
    if attachment is not None:
        await _attachments.delete(session, attachment, user=actor)
    return True


async def remove_project_media(session: AsyncSession, project_id: int) -> int:
    """Delete the recordings of every meeting of the project (before the project goes); how many."""
    meetings = await session.execute(
        select(Meeting).where(
            Meeting.project_id == project_id,
            or_(Meeting.media_attachment_id.is_not(None), Meeting.media_original_attachment_id.is_not(None)),
        )
    )
    removed = 0
    for meeting in meetings.scalars().all():
        removed += await remove_media_file(session, meeting, None)
    return removed


def sweep_stale_parts(upload_dir: Path, older_than: datetime) -> int:
    """Remove ``.media-*.part`` files last written before *older_than*: uploads a killed process left behind."""
    if not upload_dir.is_dir():
        return 0
    cutoff = older_than.timestamp()
    removed = 0
    for path in upload_dir.glob(PART_GLOB):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def mark_deleted(meeting: Meeting, actor: User | None) -> None:
    """Record on the meeting that its media file was deleted, and by whom (None: retention); its metadata goes."""
    clear_probe(meeting)
    meeting.media_deleted_at = utcnow()
    meeting.media_deleted_by_id = actor.id if actor is not None else None


async def project_media_bytes(
    session: AsyncSession,
    project_id: int,
    visible: ColumnElement[bool] | None = None,
    *,
    excluding_meeting_id: int | None = None,
) -> int:
    """The total size of the media files of the project's meetings (a kept original included), in one query.

    Only the meetings *visible* (a meetings predicate) selects, when given:
    the meeting list's total for a reader. Without it, every meeting: the
    project quota (``meeting_media_limits``), which also leaves out the
    meeting whose recording an upload replaces (*excluding_meeting_id*).
    """
    stmt = (
        select(func.coalesce(func.sum(Attachment.filesize), 0))
        .select_from(Meeting)
        .join(
            Attachment,
            or_(Attachment.id == Meeting.media_attachment_id, Attachment.id == Meeting.media_original_attachment_id),
        )
        .where(Meeting.project_id == project_id)
    )
    if visible is not None:
        stmt = stmt.where(visible)
    if excluding_meeting_id is not None:
        stmt = stmt.where(Meeting.id != excluding_meeting_id)
    return int(await session.scalar(stmt) or 0)
