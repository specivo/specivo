"""Access checks of the meetings module: the module gate, the permissions and the "on behalf of" guard.

Every meetings route and service write goes through here, so the answers are
the same everywhere:

- **Module off, or no** ``view_meetings``: 404, for every route of the
  project, administrators included for a switched-off module
  (:func:`require_access`). A meeting the reader may not open is 404 as well
  (``MeetingService.get_for_reader``). For an agent acting for a person,
  "may open" already means both may (``meeting_visibility``, rule 5), so a
  meeting its person may not open is 404 for reads and writes alike. An
  agent whose person is not active is refused before any route runs (403
  ``on_behalf_of_inactive``, ``acting_principal.require_active_person``).
- **A write by an agent to a meeting only its person may not open** is 404
  like any hidden meeting, and still audited as before the read rule hid it
  (:func:`audit_hidden_write`: ``on_behalf_of_refused`` with
  ``on_behalf_of_not_permitted``, the actor, key and person, no meeting),
  throttled and written after the response, with the same queries before
  it as a 404 for a meeting that does not exist.
- **Checked again under the row lock**: every write to an existing meeting
  (its fields, participants, delete, links, transcript, speakers, media)
  takes the meeting's row lock and checks there that the actor, and an
  agent's person, may still open it and hold the requested permission
  (:func:`recheck_under_lock`; a transcript import and a recording upload run the whole
  ``transcript_access.recheck`` instead). Someone who lost the meeting while
  the request waited gets the 404 above.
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
from sqlalchemy.exc import InvalidRequestError

from specivo.core.account_status import may_use_api_key
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.permission_service import (
    ModuleAccess,
    Permission,
    check_module_permission,
    clear_role_cache,
    module_access,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project


def meeting_not_found() -> NotFoundError:
    """The one 404 of a meeting the reader may not open, or of a project whose meetings they may not read."""
    return NotFoundError(_("Meeting not found"))


async def lock_meeting(session: AsyncSession, meeting: Meeting) -> None:
    """Take the meeting's row lock (writers queue on it); a meeting deleted meanwhile is not found.

    Every write of the meeting's fields or participants takes it, so a check
    of the meeting made under it holds against those writes until the commit.
    Membership, role, module and account changes do not take it; they race
    with this check as with every other permission check.
    """
    try:
        await session.refresh(meeting, with_for_update=True)
    except InvalidRequestError as exc:
        raise meeting_not_found() from exc


async def refresh_write_actor(session: AsyncSession, actor: User, not_found: Callable[[], NotFoundError]) -> User:
    """Reload the actor and discard cached roles after a meeting or series write takes its lock.

    An account that may no longer act the way this call came in is refused with
    *not_found*: a locked or unverified one keeps its API keys (``account_status``).
    """
    fresh = await session.get(User, actor.id, populate_existing=True)
    if fresh is None:
        raise not_found()
    by_key = acting_principal.through_key(fresh.id)
    if not (may_use_api_key(fresh) if by_key else fresh.status == "active"):
        raise not_found()
    clear_role_cache(session)
    return fresh


async def recheck_under_lock(session: AsyncSession, actor: User, permission: Permission, meeting: Meeting) -> None:
    """Lock the meeting and recheck visibility and permission using the current account and roles.

    Every write that acts on an existing meeting calls this right after the
    "on behalf of" guard, before it reads or changes anything: a participant
    change, restriction or delete committed since the route found the meeting
    refuses the write. The refusal is the answer the route gives for a meeting
    the caller may not open (404 "Meeting not found"), whoever lost the
    meeting: a plain user, an agent by its own rights, or the person it acts
    for; the last case is audited as that 404 is (:func:`audit_hidden_write`).
    Losing only the permission is 403. The meeting row holds the locked state afterwards.
    """
    await lock_meeting(session, meeting)
    actor = await refresh_write_actor(session, actor, meeting_not_found)
    await _require_opens(session, actor, permission, meeting)
    await require_actor_write_permission(session, actor, meeting.project_id, permission)
    await acting_principal.require(session, actor, permission, meeting.project_id, (), check_actor=False)


async def _require_opens(session: AsyncSession, actor: User, permission: Permission, meeting: Meeting) -> None:
    """404 (audited as the route's) unless *actor*, and an agent's person, may open *meeting* now."""
    from specivo.services.meeting_visibility import is_visible

    if not await is_visible(session, meeting, actor):
        await audit_hidden_write(session, actor, permission, meeting.project_id, meeting.number)
        raise meeting_not_found()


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
    await require_actor_write_permission(session, user, project.id, permission, request)


async def require_actor_write_permission(
    session: AsyncSession, user: User, project_id: int, permission: Permission, request: Request | None = None
) -> None:
    """Check the actor's write permission once meeting or series visibility has been established."""
    if permission is Permission.VIEW_MEETINGS:
        return
    if await check_module_permission(session, user, project_id, permission, request=request):
        return
    if permission is Permission.DELETE_MEETINGS:
        raise PermissionDeniedError(_("You do not have permission to delete meetings"))
    if permission is Permission.MANAGE_DECISIONS:
        raise PermissionDeniedError(_("You do not have permission to manage decisions"))
    if permission is Permission.MANAGE_PROJECT:
        raise PermissionDeniedError(_("You do not have permission to manage this project"))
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
    this once more for that project, with its own permission. With *meeting*,
    the agent and its person must still open it: 404 as from the route (and
    audited the same way), the answer :func:`recheck_under_lock` gives too.
    """
    await acting_principal.require(session, actor, permission, project_id, list(items))
    if meeting is not None and _acts_for_someone_else(actor):
        # Before the write the person's loss of the meeting is the route's 404, as under the lock.
        await _require_opens(session, actor, permission, meeting)


def _acts_for_someone_else(actor: User) -> bool:
    principal = acting_principal.principal_for(actor.id)
    return principal is not None and principal.acts_for_someone_else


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
    from specivo.services.meeting_visibility import is_visible

    person = await session.get(User, principal.on_behalf_of_id)
    if person is not None and await is_visible(session, meeting, person):
        return
    await acting_principal.audit_refusal(
        session, actor, principal, permission, meeting.project_id, acting_principal.CODE_NOT_PERMITTED
    )
    raise acting_principal.OnBehalfOfError(
        acting_principal.CODE_NOT_PERMITTED, _("The person this agent works for may not make this change.")
    )


async def audit_hidden_write(
    session: AsyncSession, actor: User, permission: Permission, project_id: int, number: int
) -> None:
    """Audit a write or an audited read an agent attempted on a meeting hidden from it only by the person it acts for.

    Called on the 404 of a write (``MeetingService.get_for_reader`` with
    ``audit_as``; the transcript preview counts as one, it needs
    ``manage_meetings`` too), and of a read that is audited itself, with
    ``view_meetings``: a recording played or downloaded
    (``meeting_media_files``). The answer stays 404, so the agent learns
    nothing; the row is the one :func:`person_sees` writes for a refused
    write, with *permission* the one asked for (event ``on_behalf_of_refused``, reason
    ``on_behalf_of_not_permitted``, the actor, its API key, the person, the
    project and *permission*, never the meeting). Nothing is written for
    anyone else, nor when the agent could not make the write by its own
    rights either (it could not open the meeting, or lacks *permission*): a
    404 or 403 that is not a refusal on behalf of somebody.

    The answer must not tell the agent which case it was in, by its timing
    either: a distinct write permission is checked even when the meeting
    was not found, so a hidden meeting and one that does not exist take the
    same queries. In a request the row itself is written after
    the response (``acting_principal.audit_refusal``). That last part needs
    the request's audit context: a meeting write reached without one (a
    future MCP tool on a transport that drops it) would decide and write the
    row before answering, and must hold it back the same way.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    from specivo.services.meeting_visibility import opens_alone

    opens = await opens_alone(session, actor, project_id, number)
    permitted = permission is Permission.VIEW_MEETINGS or await check_module_permission(
        session, actor, project_id, permission
    )
    if not (opens and permitted):
        return
    await acting_principal.audit_refusal(
        session, actor, principal, permission, project_id, acting_principal.CODE_NOT_PERMITTED
    )
