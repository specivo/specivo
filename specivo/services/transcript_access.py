"""The one complete access check of a transcript preview or import, run again under the meeting's lock.

An import reads its upload and parses it with no database connection held,
which can take seconds. Anything may change meanwhile: the caller's roles or
membership, their API key (revoked, expired, narrowed to other projects), the
meeting's visibility, or the meeting itself. So the same check runs before the
body is read (:func:`authorize`, from the router and later MCP) and again
after the parse, with the meeting's row lock held (:func:`recheck`), from
fresh rows, before anything is written:

1. the caller may still act the way it signed in, with the checks and
   answers of the request start (``request_credentials``; 401, or 403 for
   a key's IP allowlist and the SSO key policy): a
   session needs an ``active`` account and a session that was not revoked
   meanwhile (logout, an admin's revoke, a password change); an API key
   needs an account that is not ``deactivated``, a key still active and
   unexpired, the request's address in the key's IP allowlist and an SSO
   policy that does not refuse the account's keys. The key's project limit
   and the person it works for are resolved again;
2. the project exists and the caller reaches it within the key's limit, the
   ``meetings`` module is on and the caller holds ``view_meetings`` (404);
3. the caller may open the meeting (404, also for a deleted meeting), and
   so may the person an agent works for (``meeting_visibility``, rule 5);
4. the caller holds ``manage_meetings`` (403);
5. "on behalf of": the person an agent works for holds it too
   (403 ``on_behalf_of_not_permitted``).

Every refusal uses the module's usual answers, which name neither the meeting
nor anything in it. A permission refusal is audited with the HTTP request
when there is one, as on the other meetings routes.

The import dialog's preview also reads the meeting's
passage count, links, redactions and kept speaker names after the parse
without a second check: the reader held ``manage_meetings`` a moment before.
"""

from __future__ import annotations

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, UnauthorizedError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import acting_principal, request_credentials
from specivo.services.api_key_scope import activate_api_key_scope
from specivo.services.enabled_module_cache import clear_module_cache
from specivo.services.meeting_access import guard, meeting_not_found, require_access
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.services.project_service import ProjectService

_projects = ProjectService()
_meetings = MeetingService()


async def _refresh_credentials(session: AsyncSession, actor: User, request: Request | None) -> None:
    """Refused unless the caller may still act as it signed in (``request_credentials``); key limit read again."""
    # FOR SHARE until the transaction ends: not deactivated between this check and the commit.
    current = await session.get(User, actor.id, populate_existing=True, with_for_update={"read": True})
    if current is None:
        raise UnauthorizedError(_("Your account is not active."))
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        await request_credentials.recheck_session(session, current, request)
        return
    key = await request_credentials.recheck_api_key(session, current, principal.api_key_id, request)
    await activate_api_key_scope(session, key)
    # A service account may have been given another person to work for meanwhile.
    await acting_principal.activate_checked(session, current, key, principal.agent_session_id)


async def _check(session: AsyncSession, project: Project, number: int, actor: User, request: Request | None) -> Meeting:
    # Fresh roles and module answers: a module switched off since ``authorize`` refuses the recheck.
    clear_role_cache(session)
    clear_module_cache(session)
    await _refresh_credentials(session, actor, request)
    await _projects.require_project_access(session, project, actor)
    await require_access(session, actor, project, request=request)
    meeting = await _meetings.get_for_reader(session, project, number, actor, audit_as=Permission.MANAGE_MEETINGS)
    await require_access(session, actor, project, Permission.MANAGE_MEETINGS, request=request)
    await guard(session, actor, Permission.MANAGE_MEETINGS, project.id, meeting=meeting)
    return meeting


async def authorize(
    session: AsyncSession, project_key: str, number: int, actor: User, request: Request | None = None
) -> tuple[Project, Meeting]:
    """The project and meeting *actor* may preview and import into; see the module docstring.

    *request* is the HTTP request when there is one: a permission refusal is
    then audited with it (address, user agent, route), as on every meetings
    route. MCP and tasks pass none, as for their other checks.
    """
    try:
        project = await _projects.get_by_key(session, project_key.upper())
        await _projects.require_project_access(session, project, actor)
    except NotFoundError:
        # The key as written: the stored one would name a hidden project (or a retired key's new name).
        raise NotFoundError(f"Project '{project_key}' not found") from None
    return project, await _check(session, project, number, actor, request)


async def recheck(
    session: AsyncSession, project_id: int, number: int, actor: User, request: Request | None = None
) -> Meeting:
    """The same check again from fresh rows, after the meeting's row lock is taken; 404 for a deleted meeting."""
    project = await session.get(Project, project_id, populate_existing=True)
    if project is None:
        raise meeting_not_found()
    return await _check(session, project, number, actor, request)
