"""Who gets which file of a meeting's recording: the one decision for every route that serves it.

A meeting has one recording, the file as uploaded (``meetings.media_attachment_id``).
It is played and downloaded, as it is, by everyone who may open the meeting,
on the meeting's own routes (``.../media/stream/``, ``.../media/download/``;
``meeting_media_files``), with the hardened file headers (content type
sniffed at upload against the allow-list, ``nosniff``, a sandbox CSP, CORP;
anything that is not an allowed media type is a download). Any other
``Meeting`` attachment is served to nobody: 404, as for a file the reader
may not see. The generic attachment routes serve no ``Meeting`` attachment
at all (``AttachmentService.get_visible``).

**After a redaction** the recording still holds the words the transcript
hides, and the passage times point at them. So while a meeting has any
redaction its recording is served only to a reader allowed to see redacted
text (a signed-in global or project administrator,
``conversations.api.can_see_redacted``); everyone else, every API key
included, gets 404, as for a file they may not see.

Playing uploads as they are has risks an administrator should know (a
crafted file can target the browser's media decoder; a recording can carry
personal metadata); Admin, Settings, Meeting recordings and the
configuration guide say so. Uploads that ffprobe cannot read are discarded
(``meeting_media_probe``), which does not protect the decoder either.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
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
    meeting's media routes decide through it alone
    (``meeting_media_files``).
    """
    if meeting.media_attachment_id is None or attachment_id != meeting.media_attachment_id:
        return None
    if await conversations.has_redactions(
        session, meeting.conversation_id
    ) and not await conversations.can_see_redacted(session, user, meeting.project_id):
        return None
    return MediaFile(attachment_id)
