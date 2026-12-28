"""Finding the chat a request names, as every conversations route finds it.

One place for the order of the checks, so every route answers alike:

1. the project, if the caller may reach it (404);
2. the conversations module and ``view_conversations`` (404, administrators
   included for a switched-off module);
3. a chat the caller may open (404, the same for a missing one; for an agent
   acting for a person, both may: ``conversations.access``);
4. the write permission, when there is one (403).

A 404 at step 2 or 3 of a write that only an agent's person caused is audited
(``on_behalf_of_refused``), without naming the chat.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.conversations import api as conversations
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.services.permission_service import ModuleAccess, Permission, check_permission, module_access
from specivo.services.project_service import ProjectService

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

_projects = ProjectService()
_GRANTED = ModuleAccess.GRANTED


async def find_project(
    session: AsyncSession,
    project_key: str,
    user: User,
    permission: Permission = Permission.VIEW_CONVERSATIONS,
    *,
    request: Request | None = None,
) -> Project:
    """The project whose conversations *user* reads (404), holding *permission* there (403)."""
    project = await _projects.get_readable_by_key(session, project_key.upper(), user)
    answer = await module_access(session, user, project.id, Permission.VIEW_CONVERSATIONS, request=request)
    if answer is not _GRANTED:
        raise conversations.conversation_not_found()
    await _require(session, user, project, permission, request)
    return project


async def find_chat(
    session: AsyncSession,
    project_key: str,
    number: int,
    user: User,
    permission: Permission = Permission.VIEW_CONVERSATIONS,
    *,
    request: Request | None = None,
) -> tuple[Project, conversations.Conversation]:
    """The project and chat *number* *user* may open, then hold *permission* on; see the module docstring."""
    project = await _projects.get_readable_by_key(session, project_key.upper(), user)
    audit_as = None if permission is Permission.VIEW_CONVERSATIONS else permission
    if await module_access(session, user, project.id, Permission.VIEW_CONVERSATIONS, request=request) is not _GRANTED:
        if audit_as is not None:
            await conversations.audit_hidden_write(session, user, audit_as, project.id, conversations.KIND_CHAT, number)
        raise conversations.conversation_not_found()
    chat = await conversations.find_for_reader(
        session, user, project.id, conversations.KIND_CHAT, number, audit_as=audit_as
    )
    await _require(session, user, project, permission, request)
    return project, chat


async def _require(
    session: AsyncSession, user: User, project: Project, permission: Permission, request: Request | None
) -> None:
    if permission is Permission.VIEW_CONVERSATIONS:
        return
    if not await check_permission(user, project.id, permission, session, request):
        if permission is Permission.DELETE_CONVERSATIONS:
            raise PermissionDeniedError(_("You do not have permission to delete conversations"))
        if permission is Permission.MANAGE_PROJECT:
            raise PermissionDeniedError(_("You do not have permission to manage this project"))
        raise PermissionDeniedError(_("You do not have permission to manage conversations"))
