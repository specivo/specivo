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


async def is_played(session: AsyncSession, attachment: Attachment) -> bool:
    """Whether *attachment* (of a meeting) is the file its meeting plays now."""
    meeting = await session.get(Meeting, attachment.container_id)
    if meeting is None:
        return False
    return played_attachment_id(meeting, await conversion_on(session)) == attachment.id


async def may_open_file(session: AsyncSession, user: User, attachment: Attachment) -> bool:
    """Whether *user*, who may open the meeting, may get this file of it (see the module docstring)."""
    if await is_played(session, attachment):
        return True
    meeting = await session.get(Meeting, attachment.container_id)
    return meeting is not None and await may_get_original(session, user, meeting.project_id)
