"""Access checks of the meetings module: the module gate, the permissions and the "on behalf of" guard.

Every meetings route and service write goes through here, so the answers are
the same everywhere:

- **Module off, or no** ``view_meetings``: 404, for every route of the
  project, administrators included for a switched-off module
  (:func:`require_access`). A meeting the reader may not open is 404 as well
  (``MeetingService.get_for_reader``). For an agent acting for a person,
  "may open" already means both may (``meeting_visibility``, rule 5), so a
  meeting its person may not open is 404 for reads and writes alike, and an
  agent whose person is inactive finds no meeting (404 before the guard's
  403 ``on_behalf_of_inactive``, which still answers a create).
- **Can open, lacks the write permission** (``manage_meetings``,
  ``delete_meetings``): 403.
- **An agent acting for a person** (a service account whose key works for
  someone): :func:`guard` runs ``acting_principal.require`` for the project
  and every issue or page the write touches, so both the account and the
  person must hold the permission and see those items, and then also checks
  that the person may open the meeting itself. A service account that is a
  participant of a restricted meeting therefore cannot read or change it for
  someone who is not (404), and after the write (:func:`person_sees`) the
  person must still be able to open the meeting. Refusals of the guard are
  403 ``on_behalf_of_not_permitted`` and audited without naming the meeting
  or any item.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from fastapi import Request

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.services import acting_principal
from specivo.services.permission_service import ModuleAccess, Permission, check_permission, module_access

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User


def meeting_not_found() -> NotFoundError:
    """The one 404 of a meeting the reader may not open, or of a project whose meetings they may not read."""
    return NotFoundError(_("Meeting not found"))


async def require_access(
    session: AsyncSession,
    user: User,
    project: Project,
    permission: Permission = Permission.VIEW_MEETINGS,
    *,
    request: Request | None = None,
) -> None:
    """Refuse unless the module is on and *user* reads meetings in *project* (404) and holds *permission* (403)."""
    answer = await module_access(session, user, project.id, Permission.VIEW_MEETINGS, request=request)
    if answer is not ModuleAccess.GRANTED:
        raise meeting_not_found()
    if permission is Permission.VIEW_MEETINGS:
        return
    if not await check_permission(user, project.id, permission, session, request):
        if permission is Permission.DELETE_MEETINGS:
            raise PermissionDeniedError(_("You do not have permission to delete meetings"))
        raise PermissionDeniedError(_("You do not have permission to manage meetings"))


async def guard(
    session: AsyncSession,
    actor: User,
    permission: Permission,
    project_id: int,
    *,
    meeting: Meeting | None = None,
    items: Iterable[acting_principal.Item] = (),
) -> None:
    """The "on behalf of" guard of a meeting write; a no-op unless *actor* is an agent acting for someone else.

    *items* are the issues and pages (``("issue", id)``, ``("wiki_page", id)``)
    of *project_id* the write touches; a write touching another project calls
    this once more for that project, with its own permission.
    """
    await acting_principal.require(session, actor, permission, project_id, list(items))
    if meeting is not None:
        await person_sees(session, actor, permission, meeting)


async def person_sees(session: AsyncSession, actor: User, permission: Permission, meeting: Meeting) -> None:
    """Refuse unless the person an agent acts for may open *meeting*; a no-op for anyone else.

    Called before a write (the person must see what is changed; the read rule
    already hides such a meeting, so this is a second line) and again after
    it (a write must not leave the person unable to open the meeting: a
    restricted meeting without them, or one made restricted). A refusal
    after the write raises, and the request's transaction is rolled back.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    from specivo.models.user import User as UserModel
    from specivo.services.meeting_visibility import is_visible

    person = await session.get(UserModel, principal.on_behalf_of_id)
    if person is not None and await is_visible(session, meeting, person):
        return
    await acting_principal.audit_refusal(
        session, actor, principal, permission, meeting.project_id, acting_principal.CODE_NOT_PERMITTED
    )
    raise acting_principal.OnBehalfOfError(
        acting_principal.CODE_NOT_PERMITTED, _("The person this agent works for may not make this change.")
    )
