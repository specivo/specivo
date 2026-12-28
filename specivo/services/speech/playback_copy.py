"""The playback copy a conversion made: fetched from the service and stored as the meeting's recording.

:func:`fetch` streams the job's output (``GET /v1/files/{id}/content``) into
a ``.media-*.part`` file of the attachments directory, as an upload is
received (``meeting_media_upload``): at most the meeting media file limit,
hashed on the way, its type told from its first bytes (an accepted audio or
video container, else it is refused). No database connection is held during
the transfer.

:func:`store` then makes it the meeting's recording under the meeting's row
lock, when the meeting still holds the recording that was sent (a recording
replaced or deleted meanwhile drops the copy: ``discarded``). The free space
and the project's quota are checked as for an upload, counting the original
too. The original is kept (``meetings.media_original_attachment_id``; deleted
with the recording). The copy then goes through the upload's checks: its probe
(ffprobe, in the media worker) is queued, so a copy that cannot be played is
handled as an upload is and the original comes back. With
``speech.playback_copy`` = ``replace_original`` the original is deleted only
once the copy probed fine (:func:`drop_replaced_original`, from the probe);
while the meeting is under a legal hold it stays, then and afterwards.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.attachment import Attachment
from specivo.models.speech_job import KIND_CONVERT, RESULT_STORED, SpeechJob
from specivo.services import domain_events
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_access import lock_meeting
from specivo.services.meeting_media_access import download_only
from specivo.services.meeting_media_limits import check_stored
from specivo.services.meeting_media_service import media_stored
from specivo.services.meeting_media_store import adopt_file, remove_kept_original
from specivo.services.meeting_media_types import SNIFF_BYTES, sniff
from specivo.services.meeting_media_upload import PART_PREFIX, ReceivedMedia, file_limit

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User
    from specivo.services.speech.client import SpeechClient

KEEP_ORIGINAL = "keep_original"
REPLACE_ORIGINAL = "replace_original"


def _refused(code: str, message: str) -> AppError:
    return AppError(code=code, message=message, status_code=422)


@dataclass
class _Writer:
    """Bytes of the copy as they arrive: written, counted, hashed, the head kept for the type check."""

    received: ReceivedMedia
    limit: int
    head: bytes = b""

    def __post_init__(self) -> None:
        self._hash = hashlib.sha256()
        self._handle = self.received.path.open("wb")

    def write(self, chunk: bytes) -> None:
        self.received.filesize += len(chunk)
        if self.received.filesize > self.limit:
            raise _refused("copy_too_large", _("The playback copy is larger than a meeting recording may be."))
        if len(self.head) < SNIFF_BYTES:
            self.head += chunk[: SNIFF_BYTES - len(self.head)]
        self._hash.update(chunk)
        self._handle.write(chunk)

    def close(self) -> None:
        self._handle.close()
        self.received.sha256 = self._hash.hexdigest()


async def fetch(client: SpeechClient, file_id: str) -> ReceivedMedia:
    """Stream the output file *file_id* into a part file; refused (and removed) when too large or not media."""
    directory = AttachmentService.upload_dir() / MEETING_MEDIA_SUBDIR
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
    received = ReceivedMedia(path=directory / f"{PART_PREFIX}{uuid.uuid4().hex}.part")
    writer = _Writer(received, file_limit())
    try:
        async with client.file_content(file_id) as chunks:
            async for chunk in chunks:
                await asyncio.to_thread(writer.write, chunk)
        writer.close()
        kind = sniff(writer.head)
        if kind is None or received.filesize == 0:
            raise _refused("copy_not_media", _("The playback copy is not an audio or video file Specivo accepts."))
    except BaseException:
        writer.close()
        received.discard()
        raise
    received.content_type = kind
    received.filename = f"playback{_extension(kind)}"
    return received


def _extension(content_type: str) -> str:
    from specivo.services.meeting_media_types import EXTENSIONS

    return EXTENSIONS.get(content_type, "")


async def store(session: AsyncSession, job: SpeechJob, meeting: Meeting, received: ReceivedMedia, author: User) -> bool:
    """Make *received* the meeting's recording (see the module docstring); False when the copy was dropped.

    The caller removes *received* when this raises or returns False, and commits.
    """
    await lock_meeting(session, meeting)
    if meeting.media_attachment_id is None or meeting.media_attachment_id != job.attachment_id:
        return False
    if download_only(meeting):
        return False  # the original became download only meanwhile: it is never set aside for a copy
    if meeting.media_original_attachment_id is not None:
        return False  # the recording already is a copy: its original is never replaced by it
    original_id = meeting.media_attachment_id
    original = await session.get(Attachment, original_id)
    # The original stays next to the copy (in both modes until the copy is probed): the quota counts both.
    kept_bytes = original.filesize or 0 if original is not None else 0
    await check_stored(session, meeting, received.filesize + kept_bytes, AttachmentService.upload_dir())
    copy = await adopt_file(session, meeting, received, author)
    meeting.media_attachment_id = copy.id
    meeting.media_original_attachment_id = original_id
    await media_stored(session, meeting)
    await session.flush()
    await domain_events.meeting_media_changed(session, meeting, author)
    return True


async def drop_replaced_original(session: AsyncSession, meeting: Meeting) -> bool:
    """After a playback copy probed fine: delete the kept original when its conversion asked to replace it."""
    if meeting.media_original_attachment_id is None:
        return False
    job = await session.scalar(
        select(SpeechJob)
        .where(
            SpeechJob.meeting_id == meeting.id,
            SpeechJob.kind == KIND_CONVERT,
            SpeechJob.result == RESULT_STORED,
            SpeechJob.attachment_id == meeting.media_original_attachment_id,
        )
        .order_by(SpeechJob.id.desc())
        .limit(1)
    )
    if job is None or (job.options or {}).get("playback_copy") != REPLACE_ORIGINAL:
        return False
    if await conversations.retention.held_among(session, [meeting.conversation_id]):
        return False
    return await remove_kept_original(session, meeting, None)
