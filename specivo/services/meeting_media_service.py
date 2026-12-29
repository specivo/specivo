"""Meeting media: upload or replace a meeting's recording, delete it keeping the transcript, retention.

One audio or video file per meeting (``meeting_media_store`` describes how it
is stored). Every write needs ``manage_meetings`` on a meeting the caller may
open, and runs the "on behalf of" guard; a meeting the caller (or an agent's
person) may not open is 404, as everywhere in the module
(``meeting_access``).

- **Upload** (:meth:`MeetingMediaService.store`): the route receives the body
  first, with no database connection held (``meeting_media_upload``); then
  the whole access check runs again under the meeting's row lock
  (``transcript_access.recheck``), the caller's credentials included: a
  session revoked meanwhile, or an API key revoked, expired, outside its IP
  allowlist or refused by the SSO policy meanwhile, gets the request start's
  answer (401, 403 for the allowlist and the SSO policy) and nothing is
  stored (``request_credentials``); free space and the project's quota are
  checked again with the file on disk (``meeting_media_limits.check_stored``),
  the file is renamed into place as the meeting's attachment, and a previous file is deleted (after the commit).
  ``media_deleted_*`` are cleared. Then :func:`media_stored` runs: the
  file's technical metadata becomes ``pending`` and its probe is queued
  after the commit (``meeting_media_probe``).
  **Same bytes as a suspect file.** Before the previous file goes, the
  upload's SHA-256 is looked up across the instance: when any meeting's
  recording with the same ``content_hash`` crashed ffprobe or is kept
  download only (``meeting_media_probe.crashed_copy``), the new recording
  gets the download-only mark in the same transaction, so it is never
  served inline while its own probe is pending; a probe that succeeds
  lifts it, audited, as for any marked recording. The uploader sees the
  usual download-only notice and no detail of the match (that a pending
  upload is download only does tell them the bytes crashed somewhere);
  the audit row
  ``meeting_media_download_only_inherited`` (instance administrators only)
  names the matched meeting and attachment.
- **Delete** (:meth:`MeetingMediaService.delete`): the file goes, passages
  and their times stay; ``media_deleted_at`` and ``media_deleted_by_id`` are
  set and the technical metadata is cleared. ``media_url`` is a separate field and is not touched.
- **Retention** (:meth:`MeetingMediaService.expire`): the project setting
  ``meeting_media_retention_days`` (0 or missing keeps media). The daily
  task deletes the file of every meeting of such a project held (ended, else
  started) longer ago than that, sets ``media_deleted_at`` with no user and
  writes ``meeting_media_expired``. A meeting with only a ``media_url`` has
  nothing to delete. Running it again finds nothing more.
- **Legal hold** (``conversations.set_legal_hold``): the recording of a held
  meeting stays. Deleting or replacing it is 409 ``conversation_on_hold``,
  before the body of an upload is received too; a first recording may be
  added. The retention passes the meeting by until the hold is cleared.
  Setting a hold waits for the meeting's row lock, which every path here takes.

Audit rows (``meeting_media_uploaded``, ``meeting_media_deleted``,
``meeting_media_download_only_inherited``) name the
actor and, through a key, the person acted for (``on_behalf_of``) or
``autonomous``; never the file name.

With the project's ``speech.auto_transcribe`` on, an upload also starts a
speech transcription as the uploader (``speech.meeting_jobs.auto_transcribe``;
never for a restricted meeting, never failing the upload). A playback copy
from the speech service keeps the original next to it
(``media_original_attachment_id``); deleting or replacing the recording, and
the retention, delete that original too.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.constants import MEETING_MEDIA_RETENTION_SETTING
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import domain_events, meeting_media_limits, meeting_media_probe, transcript_access
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_access import guard, lock_meeting, person_sees, recheck_under_lock
from specivo.services.meeting_media_store import adopt_file, mark_deleted, remove_media_file, retention_days
from specivo.services.meeting_media_upload import ReceivedMedia
from specivo.services.meeting_service import principal_details
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

_audit = SecurityAuditService()


async def media_stored(
    session: AsyncSession, meeting: Meeting, crashed: meeting_media_probe.CrashedCopy | None = None
) -> None:
    """Runs after a recording was stored (upload or replace), in its transaction.

    The hook for work on the stored file that must not run in the request:
    its technical metadata is marked ``pending`` and its probe (ffprobe, in
    the isolated media worker) queued once the transaction commits
    (``meeting_media_probe``). With *crashed* (the same bytes crashed
    ffprobe elsewhere) the pending state carries the download-only mark.
    """
    meeting_media_probe.schedule(session, meeting)
    if crashed is not None:
        meeting_media_probe.keep_download_only(meeting)


async def _auto_transcribe(session: AsyncSession, meeting: Meeting, actor: User, request: Request | None) -> None:
    """Start the speech transcription a project asks for on every upload (never for a restricted meeting)."""
    from specivo.models.project import Project
    from specivo.services.speech import meeting_jobs

    project = await session.get(Project, meeting.project_id)
    if project is not None:
        await meeting_jobs.auto_transcribe(session, project, meeting, actor, request)


async def refuse_replacing_held(session: AsyncSession, meeting: Meeting, actor: User) -> None:
    """409 when the meeting has a recording that a legal hold keeps."""
    if meeting.media_attachment_id is None and meeting.media_original_attachment_id is None:
        return
    if await conversations.retention.held_among(session, [meeting.conversation_id]):
        raise await conversations.retention.kept_from(session, meeting.project_id, actor)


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
        await refuse_replacing_held(session, meeting, actor)
        await meeting_media_limits.check_stored(session, meeting, received.filesize, AttachmentService.upload_dir())
        # Before the previous file goes: the same bytes uploaded again to this meeting count too.
        crashed = await meeting_media_probe.crashed_copy(session, received.sha256)
        replaced = await remove_media_file(session, meeting, actor)
        attachment = await adopt_file(session, meeting, received, actor)
        meeting.media_attachment_id = attachment.id
        meeting.media_deleted_at = None
        meeting.media_deleted_by_id = None
        await media_stored(session, meeting, crashed)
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
        if crashed is not None:
            await self._log_inherited(session, meeting, actor, attachment.id, crashed)
        await domain_events.meeting_media_changed(session, meeting, actor)
        await _auto_transcribe(session, meeting, actor, request)
        return meeting

    async def _log_inherited(
        self,
        session: AsyncSession,
        meeting: Meeting,
        actor: User,
        attachment_id: int,
        crashed: meeting_media_probe.CrashedCopy,
    ) -> None:
        """Audit ``meeting_media_download_only_inherited``: the upload has the bytes of a crashed recording.

        The matched meeting may be another project's: its ids go only into
        this row, which instance administrators alone can read.
        """
        await self._log(
            session,
            AuditEvent.MEETING_MEDIA_DOWNLOAD_ONLY_INHERITED,
            meeting,
            actor,
            {
                "attachment_id": attachment_id,
                "matched_meeting_id": crashed.meeting_id,
                "matched_attachment_id": crashed.attachment_id,
            },
        )
        logger.warning(
            "Meeting media: the recording of meeting %d has the bytes of one that crashed ffprobe; kept download only",
            meeting.id,
        )

    async def delete(self, session: AsyncSession, meeting: Meeting, actor: User) -> Meeting:
        """Delete the recording, keeping the transcript; 404 when the meeting has none.

        Checked again under the meeting's row lock, like a meeting delete.
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        if meeting.media_attachment_id is None and meeting.media_original_attachment_id is None:
            raise NotFoundError(_("This meeting has no recording"))
        await refuse_replacing_held(session, meeting, actor)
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
            took_place = func.coalesce(Meeting.ends_at, Meeting.starts_at)
            due = await session.execute(
                select(Meeting)
                .where(
                    Meeting.project_id == project_id,
                    or_(Meeting.media_attachment_id.is_not(None), Meeting.media_original_attachment_id.is_not(None)),
                    took_place < now - timedelta(days=days),
                )
                .order_by(Meeting.id)
                .with_for_update(skip_locked=True)
            )
            meetings = due.scalars().all()
            kept = await conversations.retention.held_among(session, [m.conversation_id for m in meetings])
            for meeting in meetings:
                if meeting.conversation_id in kept:
                    continue
                await remove_media_file(session, meeting, None)
                mark_deleted(meeting, None)
                await session.flush()
                await self._log(session, AuditEvent.MEETING_MEDIA_EXPIRED, meeting, None, {"retention_days": days})
                await domain_events.meeting_media_changed(session, meeting, None)
                expired += 1
        return expired

    async def _log(
        self,
        session: AsyncSession,
        event: AuditEvent,
        meeting: Meeting,
        actor: User | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        details: dict[str, Any] = {"number": meeting.number, **(extra or {})}
        if actor is not None:
            details.update(principal_details(actor))
        await _audit.log_event(
            session,
            event,
            user_id=actor.id if actor is not None else None,
            resource_type="meeting",
            resource_id=meeting.id,
            project_id=meeting.project_id,
            details=details,
        )
