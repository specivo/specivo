"""What every page and fragment of a project's chats shares: rendering, the navigation, what the reader may do.

Every answer is ``private, no-store``: chats are private.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from specivo.services import acting_principal
from specivo.services.permission_service import Permission, check_permission
from specivo.web.deps import get_templates

if TYPE_CHECKING:
    from fastapi import Request
    from fastapi.responses import Response
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

HEADERS = {"Cache-Control": "private, no-store"}


@dataclass(frozen=True, slots=True)
class ChatRights:
    """What the pages offer the reader. Every action is checked again where it is done.

    ``manage``: ``manage_conversations``. ``redact``: that, signed in in a browser.
    ``hold``: may set a legal hold. ``issue``: may turn a message into an issue of the project.
    """

    manage: bool
    redact: bool
    hold: bool
    issue: bool

    @property
    def settings(self) -> bool:
        return self.manage or self.hold


async def chat_rights(db: AsyncSession, request: Request, user: User, project: Project) -> ChatRights:
    async def may(permission: Permission) -> bool:
        return await check_permission(user, project.id, permission, db, request)

    manage = await may(Permission.MANAGE_CONVERSATIONS)
    in_browser = acting_principal.in_browser(user.id)
    return ChatRights(
        manage=manage,
        redact=manage and in_browser,
        hold=in_browser and await may(Permission.MANAGE_PROJECT),
        issue=manage and await may(Permission.ADD_ISSUES),
    )


def render(request: Request, template: str, context: dict[str, Any], status_code: int = 200) -> Response:
    response = get_templates().TemplateResponse(request, template, context=context, status_code=status_code)
    response.headers.update(HEADERS)
    return response


def nav(user: User, project: Project) -> dict[str, Any]:
    return {"user": user, "project": project, "active_project": project, "active_page": "conversations"}
