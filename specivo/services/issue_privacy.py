"""An issue's privacy flag: the tracker's default, and who may set it otherwise.

A new issue (and a recurring pattern's template) takes its tracker's
``private_by_default`` unless the writer asks for the other value; that
override, and a later change of an issue's flag, need ``set_issues_private``
(administrators hold every permission). For an agent working for a person
the person must hold it too (``agent_write_guard.issue_privacy``, 403
``on_behalf_of_not_permitted``, audited). The recurring generator asks an
agent's person again before each run (``recurring_generation``).

Every creation path (REST, and so the web form, MCP, recurring patterns, the
importer) resolves privacy through :func:`resolve`. A change is checked by
:func:`check_change` inside ``IssueService.update``, so every caller of the
service (REST, the bulk edit, any later one) gets it.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.lookups import Tracker
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import agent_write_guard
from specivo.services.permission_service import Permission, check_permission


async def private_by_default(session: AsyncSession, tracker_id: int | None) -> bool:
    """The tracker's ``private_by_default`` (False without a tracker); 404 for an unknown tracker."""
    if tracker_id is None:
        return False
    tracker = await session.get(Tracker, tracker_id)
    if tracker is None:
        raise NotFoundError(f"Tracker {tracker_id} not found")
    return tracker.private_by_default


async def resolve(
    session: AsyncSession,
    project: Project,
    tracker_id: int | None,
    requested: bool | None,
    user: User,
    *,
    check_permission_for_override: bool = True,
) -> bool:
    """Return whether a new issue of *tracker_id* in *project* is private.

    ``requested`` None takes the tracker's ``private_by_default``. An
    explicit value that differs from it is an override, which needs
    ``set_issues_private``; without it ``PermissionDeniedError`` is raised.
    Callers replaying a decision taken earlier (the recurring-pattern
    generator, the importer) pass ``check_permission_for_override=False``.

    An override by an agent working for a person also needs the person's
    ``set_issues_private``. That guard has no switch: the generator checks
    the person before it creates anything, and the importer runs autonomous.
    """
    default = await private_by_default(session, tracker_id)
    if requested is None or requested == default:
        return default
    if check_permission_for_override and not await check_permission(
        user, project.id, Permission.SET_ISSUES_PRIVATE, session
    ):
        raise PermissionDeniedError(
            _("You do not have permission to set issue privacy")
            if requested
            else _("Issues of this tracker are private by default; you do not have permission to change that")
        )
    await agent_write_guard.issue_privacy(session, user, project.id)
    return requested


async def check_change(session: AsyncSession, issue: Issue, requested: bool | None, user: User) -> None:
    """A change of *issue*'s flag to *requested* needs ``set_issues_private``: the actor's (403), then its person's.

    Sending the current value back (or None) is not a change.
    """
    if requested is None or requested == issue.is_private:
        return
    if not await check_permission(user, issue.project_id, Permission.SET_ISSUES_PRIVATE, session):
        raise PermissionDeniedError(_("You do not have permission to change issue privacy"))
    await agent_write_guard.issue_privacy(session, user, issue.project_id)
