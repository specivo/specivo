"""Finding the meeting a request names, as every meetings route finds it.

One place for the order of the checks, so every route answers alike:

1. the project, if the caller may reach it (404);
2. the meetings module and ``view_meetings`` (404, administrators included
   for a switched-off module; ``meeting_access.require_access``);
3. a meeting the caller may open (404, the same for a missing one; for an
   agent acting for a person, both may; ``MeetingService.get_for_reader``);
4. the write permission, when there is one (403).

A 404 at step 2 or 3 that only an agent's person caused is audited
(``on_behalf_of_refused``, ``meeting_access.audit_hidden_write``) for every
write, and for a read when the route asks for it (``audit_reads``): the
recording routes do, since serving a recording is audited too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.core.exceptions import NotFoundError
from specivo.services.meeting_access import audit_hidden_write, require_access
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User

_projects = ProjectService()
_meetings = MeetingService()


async def find_meeting(
    session: AsyncSession,
    project_key: str,
    number: int,
    user: User,
    permission: Permission = Permission.VIEW_MEETINGS,
    *,
    request: Request | None = None,
    audit_reads: bool = False,
) -> tuple[Project, Meeting]:
    """The project and meeting *number* *user* may open, then hold *permission* on; see the module docstring."""
    project = await _projects.get_readable_by_key(session, project_key.upper(), user)
    meeting = await find_in_project(
        session, project, number, user, permission, request=request, audit_reads=audit_reads
    )
    return project, meeting


async def find_in_project(
    session: AsyncSession,
    project: Project,
    number: int,
    user: User,
    permission: Permission,
    *,
    request: Request | None = None,
    audit_reads: bool = False,
) -> Meeting:
    """Apply the meeting lookup and permission checks after the caller has reached the project."""
    reading = permission is Permission.VIEW_MEETINGS
    audit_as = permission if audit_reads or not reading else None
    try:
        await require_access(session, user, project, request=request)
    except NotFoundError:
        if audit_as is not None:
            await audit_hidden_write(session, user, audit_as, project.id, number)
        raise
    meeting = await _meetings.get_for_reader(session, project, number, user, audit_as=audit_as)
    if not reading:
        await require_access(session, user, project, permission, request=request)
    return meeting
