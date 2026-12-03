"""Who gets which file of a meeting's recording: the file played for its readers, the upload for administrators.

The file played (``meeting_media_store.played_attachment_id``) is served to
everyone who may open the meeting, inline, with the hardened file headers.
Any other file of the meeting, in practice the upload while a conversion is
pending, running or failed, or kept until its purge, is the **original**: it
is served only to instance administrators and the project's administrators
(``manage_project``; an agent's person must be one too), as a download and
never inline, since it may carry exploits for media decoders and personal
metadata. Anyone else gets 404 for it, as for a file they may not see.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.meeting import MeetingMediaOut
from specivo.services.meeting_media_settings import conversion_on, media_settings, original_hours
from specivo.services.meeting_media_store import media_out, played_attachment_id
from specivo.services.permission_service import Permission, check_permission


@dataclass(frozen=True)
class MediaView:
    """How a reader sees a project's recordings: whether conversion is on, the upload shown, its purge delay."""

    conversion_on: bool
    show_original: bool
    purge_hours: int | None


async def may_get_original(session: AsyncSession, user: User, project_id: int) -> bool:
    """Whether *user* administers the project (and, for an agent acting for someone, that person does too)."""
    from specivo.services import acting_principal

    if not await check_permission(user, project_id, Permission.MANAGE_PROJECT, session):
        return False
    principal = acting_principal.principal_for(user.id)
    if principal is None or not principal.acts_for_someone_else:
        return True
    person = await session.get(User, principal.on_behalf_of_id)
    return person is not None and await check_permission(person, project_id, Permission.MANAGE_PROJECT, session)


async def media_view(session: AsyncSession, reader: User, project: Project) -> MediaView:
    """The :class:`MediaView` of *reader* in *project*."""
    instance = await media_settings(session)
    on = instance.conversion == "audio"
    return MediaView(
        conversion_on=on,
        show_original=await may_get_original(session, reader, project.id),
        purge_hours=original_hours(project.settings, instance) if on else None,
    )


async def media_for(
    session: AsyncSession, reader: User, project: Project, meetings: Sequence[Meeting]
) -> dict[int, MeetingMediaOut]:
    """The recording of each of *meetings* (of *project*) as *reader* sees it, by meeting id."""
    if not any(m.media_attachment_id is not None or m.media_audio_attachment_id is not None for m in meetings):
        return {}
    view = await media_view(session, reader, project)
    return await media_out(
        session,
        meetings,
        conversion_on=view.conversion_on,
        show_original=view.show_original,
        purge_hours=view.purge_hours,
    )


@dataclass(frozen=True)
class MediaFile:
    """Which file of a meeting's recording a reader gets, and how.

    ``role`` is ``played`` (the file the meeting plays: its audio copy once
    converted, else the upload while it is played as it is; served inline to
    everyone who may open the meeting) or ``original`` (any other file of
    the meeting, in practice the upload before its purge: administrators
    only, a download, never inline).
    """

    attachment_id: int
    role: Literal["played", "original"]

    @property
    def inline(self) -> bool:
        return self.role == "played"


async def media_file(session: AsyncSession, user: User, meeting: Meeting, attachment_id: int) -> MediaFile | None:
    """The one decision on serving a meeting's recording: *attachment_id* of *meeting* for *user*, or None.

    The caller has already checked that *user* may open the meeting. None
    when the file is not the meeting's, or is its original and *user* does
    not administer the project (404 for them, as for a file they may not
    see). The attachment routes call it today; the meeting media routes
    will too.
    """
    if attachment_id == played_attachment_id(meeting, await conversion_on(session)):
        return MediaFile(attachment_id, "played")
    if attachment_id not in (meeting.media_attachment_id, meeting.media_audio_attachment_id):
        return None
    if not await may_get_original(session, user, meeting.project_id):
        return None
    return MediaFile(attachment_id, "original")


async def attachment_media_file(session: AsyncSession, user: User, attachment: Attachment) -> MediaFile | None:
    """:func:`media_file` for a ``Meeting`` attachment row."""
    meeting = await session.get(Meeting, attachment.container_id)
    return None if meeting is None else await media_file(session, user, meeting, attachment.id)
