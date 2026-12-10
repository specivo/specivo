"""Who may add a file to a container, or change one: the checks every file write runs first.

The REST upload, change and delete routes and the comment editor call these
before they write, so a refusal leaves nothing behind (no row, no file on
disk). Each runs the caller's own rule (``AttachmentService``) and then, for
an agent acting for a person, the same rule for the person
(``agent_write_guard.attachment_add`` / ``attachment_change``).

A comment's files sent with a new comment are not checked here: they ride
on the right to comment (``CommentService.create``), and the comment's own
guard (``agent_write_guard.comment_add``) runs before any file is written.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.services import agent_write_guard
from specivo.services.attachment_service import AttachmentService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.attachment import Attachment
    from specivo.models.user import User

_files = AttachmentService()


async def require_can_attach(session: AsyncSession, user: User, container_type: str, container_id: int) -> None:
    """Raise unless *user* may add a file to the container.

    404 for a container *user* may not open (it is not disclosed), 403 when
    they may not add files to it, 403 ``on_behalf_of_not_permitted`` when the
    person an agent works for may not.
    """
    if not await _files.can_view_container(session, user, container_type, container_id):
        raise NotFoundError(f"{container_type} {container_id} not found")
    if not await _files.can_attach_to_container(session, user, container_type, container_id):
        raise PermissionDeniedError(_("You do not have permission to add files here."))
    await agent_write_guard.attachment_add(session, user, container_type, container_id)


async def require_can_change(
    session: AsyncSession, user: User, attachment: Attachment, *, container_seen: bool = False
) -> None:
    """Raise unless *user* may delete *attachment* or change its description (the caller found it visible).

    403 when they may not, 403 ``on_behalf_of_not_permitted`` when the
    person an agent works for may not. *container_seen*: the caller already
    checked that the person may read the container (the comment editor).
    """
    if not await _files.can_change_attachment(session, user, attachment):
        raise PermissionDeniedError(_("You do not have permission to change this file."))
    await agent_write_guard.attachment_change(session, user, attachment, container_seen=container_seen)
