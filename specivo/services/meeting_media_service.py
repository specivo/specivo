"""Meeting media: upload or replace a meeting's recording, delete it keeping the transcript, retention.

One audio or video file per meeting (``meeting_media_store`` describes how it
is stored). Every write needs ``manage_meetings`` on a meeting the caller may
open, and runs the "on behalf of" guard; a meeting the caller (or an agent's
person) may not open is 404, as everywhere in the module
(``meeting_access``).

- **Upload** (:meth:`MeetingMediaService.store`): the route receives the body
  first, with no database connection held (``meeting_media_upload``); then
  the whole access check runs again under the meeting's row lock
  (``transcript_access.recheck``), the file is renamed into place as the
  meeting's attachment, and a previous file is deleted (after the commit).
  ``media_deleted_*`` are cleared. Then :func:`media_stored` runs: the
  file's technical metadata becomes ``pending`` and its probe is queued
  after the commit (``meeting_media_probe``), and so does its conversion
  to an audio-only copy while conversion is on (``meeting_media_convert``).
- **Retry a conversion** (:meth:`MeetingMediaService.retry_conversion`):
  starts a failed (or any unfinished) conversion again from nothing.
- **Purge originals** (:meth:`MeetingMediaService.purge_originals`): hourly,
  while conversion is on, the upload of every converted recording whose
  project's delay (``meeting_media_settings.original_hours``) has passed is
  deleted; the audio copy stays. Audited ``meeting_media_original_purged``.
- **Delete** (:meth:`MeetingMediaService.delete`): the file goes, passages
  and their times stay; ``media_deleted_at`` and ``media_deleted_by_id`` are
  set and the technical metadata is cleared. ``media_url`` is a separate field and is not touched.
- **Retention** (:meth:`MeetingMediaService.expire`): the project setting
  ``meeting_media_retention_days`` (0 or missing keeps media). The daily
  task deletes the file of every meeting of such a project held (ended, else
  started) longer ago than that, sets ``media_deleted_at`` with no user and
  writes ``meeting_media_expired``. The upload and its audio copy both go.
  A meeting with only a ``media_url`` has nothing to delete. Running it
  again finds nothing more.

Audit rows (``meeting_media_uploaded``, ``meeting_media_deleted``) name the
actor and, through a key, the person acted for (``on_behalf_of``) or
``autonomous``; never the file name.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy import Integer, Numeric, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    MEETING_MEDIA_ORIGINAL_HOURS_MAX,
    MEETING_MEDIA_ORIGINAL_HOURS_SETTING,
    MEETING_MEDIA_RETENTION_SETTING,
)
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import domain_events, meeting_media_convert, meeting_media_probe, transcript_access
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_access import guard, lock_meeting, person_sees, recheck_under_lock
from specivo.services.meeting_media_output import ImportedOutput, InvalidOutput, import_output
from specivo.services.meeting_media_settings import conversion_on, media_settings, original_hours
from specivo.services.meeting_media_store import (
    adopt_converted,
    adopt_file,
    log_media_event,
    mark_deleted,
    purge_original,
    remove_media_file,
    retention_days,
)
from specivo.services.meeting_media_upload import ReceivedMedia
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent

logger = logging.getLogger(__name__)

#: Originals the hourly purge deletes per run at most (the next run takes the rest).
PURGE_BATCH = 200


@dataclass
class ConversionOutcome:
    """What :meth:`MeetingMediaService.finish_conversion` did: whether the copy was stored, and its file."""

    applied: bool
    stored: bool = False
    path: Path | None = None

    def discard(self) -> None:
        """Remove the stored copy's file (the transaction that adopted it did not commit)."""
        if self.path is not None:
            self.path.unlink(missing_ok=True)


async def media_stored(session: AsyncSession, meeting: Meeting) -> None:
    """Runs after a recording was stored (upload or replace), in its transaction.

    The hook for work on the stored file that must not run in the request:
    its technical metadata is marked ``pending`` and its probe (ffprobe, in
    the isolated media worker) queued once the transaction commits
    (``meeting_media_probe``); while conversion is on, its conversion too
    (``meeting_media_convert``).
    """
    meeting_media_probe.schedule(session, meeting)
    meeting_media_convert.schedule(session, meeting, await conversion_on(session))


async def _take_output(
    raw: Any, output_base: Path, task_id: str, reference_ms: int | None, meeting_id: int
) -> tuple[ImportedOutput | None, tuple[str, str] | None]:
    """The checked copy of the worker's output, or why there is none (status and code).

    Never ``unavailable`` on the worker's word: that would play the upload as
    it is. A worker without ffmpeg gives a failure that may pass, and the next
    try finds its report. Runs before the meeting is locked: a large file must
    not hold its row.
    """
    result = meeting_media_convert.validated(raw)
    if result.status != "ok":
        return None, (meeting_media_convert.FAILED, result.error or "unknown")
    try:
        imported = await asyncio.to_thread(
            import_output, output_base, task_id, AttachmentService.upload_dir(), reference_ms
        )
    except InvalidOutput as refused:
        logger.warning("Meeting media: the converted file of meeting %d was refused (%s)", meeting_id, refused.code)
        return None, (meeting_media_convert.FAILED, refused.code)
    return imported, None


class MeetingMediaService:
    """See the module docstring."""

    async def store(
        self,
        session: AsyncSession,
        meeting: Meeting,
        actor: User,
        received: ReceivedMedia,
        request: Request | None = None,
    ) -> Meeting:
        """Make *received* the meeting's recording, replacing one it had; the access check runs again first.

        The caller ran ``transcript_access.authorize`` before receiving the
        body and discards *received* if this raises before the attachment row
        took it over.
        """
        await lock_meeting(session, meeting)  # 404 when the meeting was deleted meanwhile
        meeting = await transcript_access.recheck(session, meeting.project_id, meeting.number, actor, request)
        replaced = await remove_media_file(session, meeting, actor)
        attachment = await adopt_file(session, meeting, received, actor)
        meeting.media_attachment_id = attachment.id
        meeting.media_deleted_at = None
        meeting.media_deleted_by_id = None
        await media_stored(session, meeting)
        await session.flush()
        await session.refresh(meeting)
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, meeting)
        await self._log(
            session,
            AuditEvent.MEETING_MEDIA_UPLOADED,
            meeting,
            actor,
            {"replaced": replaced, "content_type": attachment.content_type, "filesize": attachment.filesize},
        )
        await domain_events.meeting_media_changed(session, meeting, actor)
        return meeting

    async def delete(self, session: AsyncSession, meeting: Meeting, actor: User) -> Meeting:
        """Delete the recording, keeping the transcript; 404 when the meeting has none.

        Checked again under the meeting's row lock, like a meeting delete.
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        if meeting.media_attachment_id is None and meeting.media_audio_attachment_id is None:
            raise NotFoundError(_("This meeting has no recording"))
        await remove_media_file(session, meeting, actor)
        mark_deleted(meeting, actor)
        await session.flush()
        await session.refresh(meeting)
        await self._log(session, AuditEvent.MEETING_MEDIA_DELETED, meeting, actor)
        await domain_events.meeting_media_changed(session, meeting, actor)
        return meeting

    async def expire(self, session: AsyncSession, now: datetime) -> int:
        """Delete the recordings past their project's retention, as of *now*; how many were deleted.

        Meetings are taken with ``SKIP LOCKED``, so one being uploaded to or
        edited is left for the next run. The caller commits.
        """
        projects = await session.execute(
            select(Project.id, Project.settings).where(Project.settings.has_key(MEETING_MEDIA_RETENTION_SETTING))
        )
        expired = 0
        for project_id, settings in projects.all():
            days = retention_days(settings)
            if days == 0:
                continue
            held = func.coalesce(Meeting.ends_at, Meeting.starts_at)
            due = await session.execute(
                select(Meeting)
                .where(
                    Meeting.project_id == project_id,
                    or_(Meeting.media_attachment_id.is_not(None), Meeting.media_audio_attachment_id.is_not(None)),
                    held < now - timedelta(days=days),
                )
                .order_by(Meeting.id)
                .with_for_update(skip_locked=True)
            )
            for meeting in due.scalars().all():
                await remove_media_file(session, meeting, None)
                mark_deleted(meeting, None)
                await session.flush()
                await self._log(session, AuditEvent.MEETING_MEDIA_EXPIRED, meeting, None, {"retention_days": days})
                await domain_events.meeting_media_changed(session, meeting, None)
                expired += 1
        return expired

    async def retry_conversion(self, session: AsyncSession, meeting: Meeting, actor: User) -> Meeting:
        """Start the recording's conversion again from nothing; 409 when there is nothing to convert.

        Needs ``manage_meetings`` (checked again under the meeting's row lock),
        conversion on, and an upload without an audio copy.
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        if meeting.media_attachment_id is None and meeting.media_audio_attachment_id is None:
            raise NotFoundError(_("This meeting has no recording"))
        if meeting.media_audio_attachment_id is not None or meeting.media_attachment_id is None:
            raise AppError("media_already_converted", _("This recording is already converted"), status_code=409)
        if not await conversion_on(session):
            raise AppError("media_conversion_off", _("Conversion of recordings is turned off"), status_code=409)
        if meeting.media_conversion_status in (meeting_media_convert.PENDING, meeting_media_convert.CONVERTING):
            raise AppError("media_conversion_running", _("This recording is being converted"), status_code=409)
        if int((meeting.media_conversion or {}).get("attempts", 0)) >= meeting_media_convert.MAX_ATTEMPTS_BY_HAND:
            raise AppError(
                "media_conversion_attempts_exhausted",
                _("This recording failed to convert too often; upload it again or delete it"),
                status_code=409,
            )
        meeting_media_convert.restart(session, meeting, utcnow())
        await session.flush()
        await session.refresh(meeting)
        await domain_events.meeting_media_changed(session, meeting, actor)
        return meeting

    async def purge_originals(self, session: AsyncSession, now: datetime) -> int:
        """Delete the uploads of converted recordings past their project's delay, as of *now*; how many.

        Due when converted at least the delay ago (exactly the delay included).
        Does nothing while conversion is off. Meetings are taken with ``SKIP
        LOCKED``; the audio copy stays; running it again finds nothing more.
        The caller commits.
        """
        instance = await media_settings(session)
        if instance.conversion != "audio":
            return 0
        own = Project.settings[MEETING_MEDIA_ORIGINAL_HOURS_SETTING]
        # As ``original_hours`` reads it: a whole number in range, else the instance default.
        number = own.astext.cast(Numeric)
        hours_sql = case(
            (
                and_(
                    func.jsonb_typeof(own) == "number",
                    number == func.trunc(number),
                    number.between(0, MEETING_MEDIA_ORIGINAL_HOURS_MAX),
                ),
                number.cast(Integer),
            ),
            else_=instance.original_retention_hours,
        )
        candidates = await session.execute(
            select(Meeting, Project.settings)
            .join(Project, Project.id == Meeting.project_id)
            .where(
                Meeting.media_attachment_id.is_not(None),
                Meeting.media_audio_attachment_id.is_not(None),
                Meeting.media_converted_at <= now - func.make_interval(0, 0, 0, 0, hours_sql),
            )
            .order_by(Meeting.media_converted_at, Meeting.id)
            .limit(PURGE_BATCH)
            .with_for_update(of=Meeting, skip_locked=True)
        )
        purged = 0
        for meeting, project_settings in candidates.all():
            hours = original_hours(project_settings, instance)
            if meeting.media_converted_at + timedelta(hours=hours) > now:
                continue
            if await purge_original(session, meeting, now):
                await log_media_event(
                    session, AuditEvent.MEETING_MEDIA_ORIGINAL_PURGED, meeting, None, {"retention_hours": hours}
                )
                await domain_events.meeting_media_changed(session, meeting, None)
                purged += 1
        return purged

    async def finish_conversion(
        self,
        session: AsyncSession,
        task_id: str,
        meeting_id: int,
        attachment_id: int,
        raw: Any,
        now: datetime,
        *,
        output_base: Path,
    ) -> ConversionOutcome:
        """Store the media worker's result *raw* for *task_id*, if the meeting still waits for that task.

        A failure is recorded with its code. Success is believed only once the
        file in *output_base* passed ``meeting_media_output.import_output``
        (copied, read as Ogg Opus, duration checked against the probed
        recording's), which runs before the meeting's row is locked;
        then it becomes the audio copy, audited ``meeting_media_converted``,
        and with a delay of 0 the upload is purged at once. The caller commits,
        and calls ``discard()`` on the outcome if the commit fails.
        """
        claimed = await meeting_media_convert.current_claim(session, meeting_id, attachment_id, task_id)
        if claimed is None:
            return ConversionOutcome(applied=False)
        imported, failure = await _take_output(raw, output_base, task_id, claimed.duration_ms, meeting_id)
        meeting = await meeting_media_convert.locked_claim(session, meeting_id, attachment_id, task_id)
        if meeting is None:  # replaced, deleted or claimed again meanwhile
            if imported is not None:
                imported.path.unlink(missing_ok=True)
            return ConversionOutcome(applied=False)
        if failure is not None or imported is None:
            status, code = failure or (meeting_media_convert.FAILED, "unknown")
            await meeting_media_convert.record_failure(session, meeting, status, code, now)
            return ConversionOutcome(applied=True)
        try:
            await self._store_copy(session, meeting, imported, now)
        except BaseException:
            imported.path.unlink(missing_ok=True)
            raise
        return ConversionOutcome(applied=True, stored=True, path=imported.path)

    async def _store_copy(
        self, session: AsyncSession, meeting: Meeting, imported: ImportedOutput, now: datetime
    ) -> None:
        audio = await adopt_converted(session, meeting, imported)
        await meeting_media_convert.record_ready(session, meeting, audio, now)
        await session.flush()
        await self._log(
            session,
            AuditEvent.MEETING_MEDIA_CONVERTED,
            meeting,
            None,
            {"content_type": audio.content_type, "filesize": audio.filesize, "duration_ms": imported.duration_ms},
        )
        instance = await media_settings(session)
        project_settings = await session.scalar(select(Project.settings).where(Project.id == meeting.project_id))
        hours = original_hours(project_settings, instance)
        if instance.conversion == "audio" and hours == 0 and await purge_original(session, meeting, now):
            await self._log(session, AuditEvent.MEETING_MEDIA_ORIGINAL_PURGED, meeting, None, {"retention_hours": 0})
        await domain_events.meeting_media_changed(session, meeting, None)

    async def _log(
        self,
        session: AsyncSession,
        event: AuditEvent,
        meeting: Meeting,
        actor: User | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        await log_media_event(session, event, meeting, actor, extra or {})
