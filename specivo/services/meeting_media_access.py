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

**Download only.** A recording whose probe crashed ffprobe
(``failed: ffprobe_crashed``, final, never probed again) may be built to
attack decoders, and the browser's is next. It is never served inline, to
anyone, administrators included: the stream route refuses it (409
``media_download_only``) for a ``Range`` request too, and the download route
sends it as ``application/octet-stream``, ``attachment``. The meeting page
shows no player for it, and the meeting's ``media`` says why
(:func:`download_only`). An administrator may probe such a recording again
(``meeting_media_reprobe``); the probe state then keeps :data:`KEPT_DOWNLOAD_ONLY`
through pending and any later failure, so it stays download only until a
probe succeeds. A new upload with the same bytes (``content_hash``) as a
recording anywhere on the instance that crashed ffprobe or carries the mark
gets the mark when it is stored (``meeting_media_service``), so it is not
played inline while its own probe is pending. Other failed or pending probes
keep playing, with the administrator's risk text above.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.constants import MEDIA_PROBE_KEPT_DOWNLOAD_ONLY
from specivo.core.i18n import gettext as _
from specivo.models.meeting import Meeting
from specivo.models.user import User

#: Probe errors that make a recording download only: the parser crashed on it, so no decoder may be given it.
DOWNLOAD_ONLY_ERRORS: frozenset[str] = frozenset({"ffprobe_crashed"})
#: Key of the probe state that keeps a recording download only while it is probed again after a crash.
KEPT_DOWNLOAD_ONLY = MEDIA_PROBE_KEPT_DOWNLOAD_ONLY


def download_only(meeting: Meeting) -> bool:
    """Whether *meeting*'s recording is served only as a download, never inline (its probe crashed ffprobe).

    Also while it is probed again after that crash (pending, or failed or
    unavailable for another reason): until a probe succeeds.
    """
    state = meeting.media_probe
    if meeting.media_attachment_id is None or meeting.media_probe_status in (None, "ok") or not isinstance(state, dict):
        return False
    if state.get(KEPT_DOWNLOAD_ONLY) is True:
        return True
    return meeting.media_probe_status == "failed" and state.get("error") in DOWNLOAD_ONLY_ERRORS


def download_only_reason() -> str:
    """Why a download-only recording does not play: the page, the API and the stream route's 409 say it."""
    return _("The recording could not be checked safely, so it can only be downloaded.")


@dataclass(frozen=True)
class MediaFile:
    """The file of a meeting's recording a reader gets: the upload, played inline when its type allows.

    *download_only*: never inline, sent as ``application/octet-stream`` (:func:`download_only`).
    """

    attachment_id: int
    download_only: bool = False


async def media_file(session: AsyncSession, user: User, meeting: Meeting, attachment_id: int) -> MediaFile | None:
    """The one decision on serving a meeting's recording: *attachment_id* of *meeting* for *user*, or None.

    The caller has already checked that *user* may open the meeting. None
    when the file is not the meeting's recording (404 for them). The
    meeting's media routes decide through it alone
    (``meeting_media_files``).
    """
    if meeting.media_attachment_id is None or attachment_id != meeting.media_attachment_id:
        return None
    if await conversations.withholds_recording(
        session, meeting.conversation_id
    ) and not await conversations.can_see_redacted(session, user, meeting.project_id):
        return None
    return MediaFile(attachment_id, download_only=download_only(meeting))
