"""Who gets which file of a meeting's recording: the one decision for every route that serves it.

A meeting has one recording, the file as uploaded (``meetings.media_attachment_id``).
It is played, as it is, for everyone who may open the meeting, with the
hardened file headers of the attachment download (content type sniffed at
upload against the allow-list, ``nosniff``, a sandbox CSP, CORP; anything
that is not an allowed media type is a download). Any other ``Meeting``
attachment is served to nobody: 404, as for a file the reader may not see.

Playing uploads as they are has risks an administrator should know (a
crafted file can target the browser's media decoder; a recording can carry
personal metadata); Admin, Settings, Meeting recordings and the
configuration guide say so. Uploads that ffprobe cannot read are discarded
(``meeting_media_probe``), which does not protect the decoder either.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.models.user import User


@dataclass(frozen=True)
class MediaFile:
    """The file of a meeting's recording a reader gets: the upload, played inline when its type allows."""

    attachment_id: int


async def media_file(session: AsyncSession, user: User, meeting: Meeting, attachment_id: int) -> MediaFile | None:
    """The one decision on serving a meeting's recording: *attachment_id* of *meeting* for *user*, or None.

    The caller has already checked that *user* may open the meeting. None
    when the file is not the meeting's recording (404 for them). The
    attachment routes call it today; the meeting media routes will too.
    """
    del session, user
    if meeting.media_attachment_id is None or attachment_id != meeting.media_attachment_id:
        return None
    return MediaFile(attachment_id)


async def attachment_media_file(session: AsyncSession, user: User, attachment: Attachment) -> MediaFile | None:
    """:func:`media_file` for a ``Meeting`` attachment row."""
    meeting = await session.get(Meeting, attachment.container_id)
    return None if meeting is None else await media_file(session, user, meeting, attachment.id)
