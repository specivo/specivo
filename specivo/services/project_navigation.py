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

from specivo.services.permission_service import Permission, projects_granting

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


@dataclass(frozen=True, slots=True)
class ProjectNavigation:
    """The module-gated sidebar entries of one project, for one reader.

    *project_id* names the project the answer is about: the sidebar uses it
    only on that project's pages.
    """

    project_id: int
    meetings: bool
    conversations: bool = False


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
