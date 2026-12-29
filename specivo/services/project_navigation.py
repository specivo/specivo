"""What a project's sidebar links for a reader: the module-gated entries they may open.

Every project page shows the same sidebar, so the answer must not depend on
which page the reader is on. The web layer works it out once per full page
load (``specivo.web.deps.load_project_navigation``) and hands it to every
template; the pages never pass it themselves.

The answer costs no query of its own on a project page: the reader's
memberships, the Non member role and the project's modules are the session's
cached answers (``permission_service``, ``enabled_module_cache``), which the
page reads anyway for its own checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.project import EnabledModule
from specivo.services.api_key_scope import acts_as_admin, project_in_scope
from specivo.services.enabled_module_cache import projects_with_module
from specivo.services.permission_service import Permission, projects_granting, user_memberships

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


_CHATS = "conversations"


@dataclass(frozen=True, slots=True)
class ProjectNavigation:
    """The module-gated sidebar entries of one project, for one reader.

    *project_id* names the project the answer is about: the sidebar uses it
    only on that project's pages.
    """

    project_id: int
    meetings: bool
    conversations: bool = False


async def links_to_own_requests(session: AsyncSession, user: User) -> bool:
    """Whether the sidebar of every page links "My client requests": *user* may see chats in some project.

    The module is on in a project whose role grants ``view_conversations``, or in any project for an
    administrator. It says nothing about the chats there: one that hides from *user*, or none at all, makes no
    difference. The answer comes from the memberships and modules every page has read; only an administrator
    who is in no such project costs a query. A public project whose non-members may see chats does not put
    the entry there; the page opens all the same.
    """
    if user.is_anonymous:
        return False
    admin = acts_as_admin(user)
    held = await user_memberships(session, user)
    granting = {
        project_id
        for project_id, roles in held.items()
        if project_in_scope(project_id) and (admin or any(role.grants(Permission.VIEW_CONVERSATIONS) for role in roles))
    }
    if await projects_with_module(session, granting, _CHATS):
        return True
    if not admin:
        return False
    anywhere = select(EnabledModule.project_id).where(EnabledModule.name == _CHATS).limit(1)
    return await session.scalar(anywhere) is not None


async def project_navigation(session: AsyncSession, user: User, project: Project) -> ProjectNavigation:
    """Work out which module-gated entries *project*'s sidebar shows to *user*.

    Meetings: the module is on and the reader holds ``view_meetings`` there,
    the rule of the meeting pages themselves (``check_module_permission``).
    An anonymous visitor never gets the entry: ``view_meetings`` is outside
    the anonymous ceiling, and the meeting pages refuse anonymous visitors.
    Conversations: the same with ``view_conversations`` and its module. The
    entry carries no count: a number of chats would be a query per page.
    """

    async def _opens(permission: Permission) -> bool:
        return project.id in await projects_granting(session, user, (project,), permission, module=True)

    if user.is_anonymous:
        return ProjectNavigation(project_id=project.id, meetings=False)
    return ProjectNavigation(
        project_id=project.id,
        meetings=await _opens(Permission.VIEW_MEETINGS),
        conversations=await _opens(Permission.VIEW_CONVERSATIONS),
    )
