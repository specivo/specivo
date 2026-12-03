"""A meeting's media file as stored: the attachment row it points at, how it is shown, how it goes.

The low-level half of meeting media, used by ``meeting_service`` (the
response, deleting a meeting) and ``meeting_media_service`` (upload, delete,
retention), so neither imports the other.

The file is an ``attachments`` row with ``container_type = 'Meeting'`` and
``container_id`` the meeting's id, referenced by
``meetings.media_attachment_id``. Storage, hashing and the removal of the file
after the commit are the attachment service's; the generic download route
serves it with range requests and the meeting's visibility
(``AttachmentService.can_view_container``). It is never in a project's
attachment lists or the search index (both take issue, comment and wiki page
files only).

Technical metadata read from the file (duration, codecs; ffprobe, in a task
queued from ``meeting_media_service.media_stored``, see ``meeting_media_probe``)
is in the ``media_probe_*`` columns of the meeting and in
:class:`~specivo.schemas.meeting.MeetingMediaOut`, with the checks of
``meeting_media_checks``.

The audio-only copy made while conversion is on (``meeting_media_convert``)
is a second attachment row of the meeting (``media_audio_attachment_id``).
Which file is played is :func:`played_attachment_id`; the upload is shown to
administrators only (``original`` in the response) while it is not the one
played, and is deleted a set time after the conversion (:func:`purge_original`).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.constants import (
    MEETING_MEDIA_RETENTION_MAX_DAYS,
    MEETING_MEDIA_RETENTION_SETTING,
    MEETING_MEDIA_SUBDIR,
)
from specivo.core.utils import utcnow
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.schemas.meeting import MeetingMediaOriginalOut, MeetingMediaOut
from specivo.services import meeting_media_convert
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_media_checks import media_checks, probe_error, stored_probe, transcript_ends
from specivo.services.meeting_media_probe import clear as clear_probe
from specivo.services.meeting_media_types import EXTENSIONS
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from specivo.services.meeting_media_output import ImportedOutput
    from specivo.services.meeting_media_upload import ReceivedMedia

CONTAINER = MEETING_CONTAINER
#: Files of uploads still arriving (``meeting_media_upload``).
PART_GLOB = ".media-*.part"

_attachments = AttachmentService()
_audit = SecurityAuditService()
#: The audio copy's type and extension.
AUDIO_TYPE = "audio/ogg"
AUDIO_EXTENSION = ".ogg"


def retention_days(settings: dict[str, Any] | None) -> int:
    """The project's media retention in days (``meeting_media_retention_days``); 0 (keep) when unset or unusable."""
    raw = (settings or {}).get(MEETING_MEDIA_RETENTION_SETTING)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return 0
    return min(raw, MEETING_MEDIA_RETENTION_MAX_DAYS)


def played_attachment_id(meeting: Meeting, conversion_on: bool) -> int | None:
    """The attachment played for *meeting*: its audio copy once converted, else the upload when it is played as it is.

    The upload is played when it was not converted (conversion off at upload,
    or before conversion existed), when no converter is installed
    (``unavailable``), and when conversion is off now. While a conversion is
    pending, running or failed, nothing is played.
    """
    if meeting.media_audio_attachment_id is not None:
        return meeting.media_audio_attachment_id
    status = meeting.media_conversion_status
    if not conversion_on or status is None or status == meeting_media_convert.UNAVAILABLE:
        return meeting.media_attachment_id
    return None


def _original_out(meeting: Meeting, row: Any, purge_hours: int | None) -> MeetingMediaOriginalOut:
    purge_at = None
    if meeting.media_converted_at is not None and purge_hours is not None:
        purge_at = meeting.media_converted_at + timedelta(hours=purge_hours)
    return MeetingMediaOriginalOut(
        attachment_id=row.id,
        url=AttachmentService.download_url(row.id),
        filename=row.filename,
        content_type=row.content_type or "application/octet-stream",
        filesize=row.filesize,
        purge_at=purge_at,
    )


@dataclass(frozen=True)
class _View:
    conversion_on: bool
    show_original: bool
    purge_hours: int | None


def _played_fields(played: Any | None) -> dict[str, Any]:
    """The response fields of the file played; all null while nothing is played."""
    if played is None:
        return {"attachment_id": None, "url": None, "content_type": None, "filesize": None}
    return {
        "attachment_id": played.id,
        "url": AttachmentService.download_url(played.id),
        "content_type": played.content_type or "application/octet-stream",
        "filesize": played.filesize,
    }


def _conversion_fields(meeting: Meeting) -> dict[str, Any]:
    error = (meeting.media_conversion or {}).get("error")
    return {
        "conversion_status": meeting.media_conversion_status,
        "conversion_error": str(error)[:200] if error else None,
        "converted_at": meeting.media_converted_at,
        "original_purged_at": meeting.media_original_purged_at,
    }


def _probe_fields(meeting: Meeting, transcript_end: int | None) -> dict[str, Any]:
    """The upload's metadata and checks; once converted, the file played is the audio copy, which plays."""
    checks = media_checks(meeting, transcript_end)
    ready = meeting.media_audio_attachment_id is not None
    return {
        "probe_status": meeting.media_probe_status,
        "probe_error": probe_error(meeting),
        "duration_ms": meeting.media_duration_ms,
        "playable": "yes" if ready else (meeting.media_playable or "unknown"),
        "unplayable_reason": None if ready else checks.unplayable_reason,
        "probe": stored_probe(meeting),
        "warnings": checks.warnings,
        "suggested_starts_at": checks.suggested_starts_at,
    }


def _one(meeting: Meeting, files: dict[int, Any], transcript_end: int | None, view: _View) -> MeetingMediaOut | None:
    upload = files.get(meeting.media_attachment_id or 0)
    played = files.get(played_attachment_id(meeting, view.conversion_on) or 0)
    shown = played or upload
    if shown is None:
        return None
    original = None
    if view.show_original and upload is not None and upload is not played:
        original = _original_out(meeting, upload, view.purge_hours)
    return MeetingMediaOut(
        filename=shown.filename,
        uploaded_at=(upload or shown).created_at,
        original=original,
        **_played_fields(played),
        **_conversion_fields(meeting),
        **_probe_fields(meeting, transcript_end),
    )


async def media_out(
    session: AsyncSession,
    meetings: Iterable[Meeting],
    *,
    conversion_on: bool,
    show_original: bool,
    purge_hours: int | None,
) -> dict[int, MeetingMediaOut]:
    """The recording of each of *meetings* that has one, with its metadata and checks, by meeting id; two queries.

    *show_original* (the reader administers the project) adds the upload while
    it is kept and not the file played; *purge_hours* (the project's delay,
    None while conversion is off) dates its purge.
    """
    holding = [m for m in meetings if _file_ids(m)]
    if not holding:
        return {}
    files = await _files(session, holding)
    ends = await transcript_ends(session, (m.id for m in holding))
    view = _View(conversion_on, show_original, purge_hours)
    built = {m.id: _one(m, files, ends.get(m.id), view) for m in holding}
    return {meeting_id: out for meeting_id, out in built.items() if out is not None}


def _file_ids(meeting: Meeting) -> list[int]:
    return [a for a in (meeting.media_attachment_id, meeting.media_audio_attachment_id) if a is not None]


async def _files(session: AsyncSession, meetings: list[Meeting]) -> dict[int, Any]:
    """The attachment rows of *meetings*' media files (the upload, the audio copy), by id; one query."""
    ids = sorted({a for m in meetings for a in _file_ids(m)})
    rows = await session.execute(
        select(
            Attachment.id, Attachment.filename, Attachment.content_type, Attachment.filesize, Attachment.created_at
        ).where(Attachment.id.in_(ids))
    )
    return {row.id: row for row in rows}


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


async def adopt_converted(session: AsyncSession, meeting: Meeting, imported: ImportedOutput) -> Attachment:
    """Make the checked copy *imported* the meeting's audio attachment, renamed into the recordings directory.

    Named after the upload, with the audio extension; its author is the
    upload's. ``imported.path`` follows the file, so the caller can still
    remove it if the transaction does not commit.
    """
    upload = await session.get(Attachment, meeting.media_attachment_id)
    if upload is None:
        raise LookupError("the meeting no longer holds its upload")
    disk_filename = f"{MEETING_MEDIA_SUBDIR}/{uuid.uuid4()}{AUDIO_EXTENSION}"
    target = AttachmentService.upload_dir() / disk_filename
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(imported.path, target)
    imported.path = target
    attachment = Attachment(
        container_type=CONTAINER,
        container_id=meeting.id,
        filename=f"{Path(upload.filename).stem or 'recording'}{AUDIO_EXTENSION}"[:255],
        disk_filename=disk_filename,
        content_type=AUDIO_TYPE,
        filesize=imported.filesize,
        author_id=upload.author_id,
        content_hash=imported.sha256,
    )
    session.add(attachment)
    await session.flush()
    return attachment


async def _delete_attachment(session: AsyncSession, attachment_id: int | None, actor: User | None) -> bool:
    if attachment_id is None:
        return False
    attachment = await session.get(Attachment, attachment_id)
    if attachment is not None:
        await _attachments.delete(session, attachment, user=actor)
    return True


async def remove_media_file(session: AsyncSession, meeting: Meeting, actor: User | None) -> bool:
    """Detach and delete the meeting's media files (the upload and its audio copy); whether there was one.

    The rows go now, the files once the transaction commits (a rollback keeps
    them). The meeting is not otherwise changed: callers that keep the
    meeting record the deletion with :func:`mark_deleted`.
    """
    upload, audio = meeting.media_attachment_id, meeting.media_audio_attachment_id
    if upload is None and audio is None:
        return False
    meeting.media_attachment_id = None
    meeting.media_audio_attachment_id = None
    await session.flush()
    await _delete_attachment(session, upload, actor)
    await _delete_attachment(session, audio, actor)
    return True


async def purge_original(session: AsyncSession, meeting: Meeting, now: datetime) -> bool:
    """Delete the upload of a converted recording, keeping its audio copy; whether there was one to delete."""
    if meeting.media_audio_attachment_id is None or meeting.media_attachment_id is None:
        return False
    upload = meeting.media_attachment_id
    # One UPDATE, not the ORM: a background purge must not move the meeting's lock_version.
    await session.execute(
        update(Meeting)
        .where(Meeting.id == meeting.id)
        .values(media_attachment_id=None, media_original_purged_at=now)
        .execution_options(synchronize_session=False)
    )
    await _delete_attachment(session, upload, None)
    await session.refresh(meeting)
    return True


async def log_media_event(
    session: AsyncSession,
    event: AuditEvent,
    meeting: Meeting,
    actor: User | None,
    details: dict[str, Any],
) -> None:
    """Write a meeting media audit row: the meeting's number, *details* and, for a person, who acted for whom."""
    from specivo.services.meeting_service import principal_details

    payload: dict[str, Any] = {"number": meeting.number, **details}
    if actor is not None:
        payload.update(principal_details(actor))
    await _audit.log_event(
        session,
        event,
        user_id=actor.id if actor is not None else None,
        resource_type="meeting",
        resource_id=meeting.id,
        project_id=meeting.project_id,
        details=payload,
    )


async def remove_project_media(session: AsyncSession, project_id: int) -> int:
    """Delete the recordings of every meeting of the project (before the project goes); how many."""
    meetings = await session.execute(
        select(Meeting).where(
            Meeting.project_id == project_id,
            or_(Meeting.media_attachment_id.is_not(None), Meeting.media_audio_attachment_id.is_not(None)),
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
    meeting_media_convert.clear(meeting)
    meeting.media_deleted_at = utcnow()
    meeting.media_deleted_by_id = actor.id if actor is not None else None


async def project_media_bytes(session: AsyncSession, project_id: int, visible: ColumnElement[bool]) -> int:
    """The total size of the media files (uploads and audio copies) of the project's meetings *visible* selects."""
    total = await session.scalar(
        select(func.coalesce(func.sum(Attachment.filesize), 0))
        .select_from(Meeting)
        .join(
            Attachment,
            or_(Attachment.id == Meeting.media_attachment_id, Attachment.id == Meeting.media_audio_attachment_id),
        )
        .where(Meeting.project_id == project_id, visible)
    )
    return int(total or 0)
