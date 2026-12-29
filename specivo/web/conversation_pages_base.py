"""What every page and fragment of a project's chats shares: rendering, the navigation, what the reader may do.

Every answer is ``private, no-store``: chats are private.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Query
from pydantic import AfterValidator

from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import ValidationError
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

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _words(text: str) -> str:
    """The database refuses some control characters in a text, and nobody searches for one."""
    return " ".join(_CONTROL.sub(" ", text).split())


#: The words of a search field in the address.
SearchWords = Annotated[str, Query(max_length=200), AfterValidator(_words)]


def message_numbers(raw: str, most: int) -> tuple[int, ...]:
    """The message numbers of ``numbers=3,17``; 422 for anything else."""
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if len(parts) > most or not all(
        part.isascii() and part.isdigit() and 0 < int(part) <= MAX_DB_INT for part in parts
    ):
        raise ValidationError(f"numbers: at most {most} message numbers, separated by commas")
    return tuple(int(part) for part in parts)


@dataclass(frozen=True, slots=True)
class ChatRights:
    """What the pages offer the reader. Every action is checked again where it is done.

    ``manage``: ``manage_conversations``. ``redact``: that, signed in in a browser.
    ``hold``: may set a legal hold. ``add_issues``: may make an issue from a client's request.
    ``reports``: may read the reports, which count issues.
    """

    manage: bool
    redact: bool
    hold: bool
    add_issues: bool
    reports: bool

    @property
    def issue(self) -> bool:
        """May turn any message into an issue of the project: that marks it as a request first."""
        return self.manage and self.add_issues

    @property
    def settings(self) -> bool:
        return self.manage or self.hold


async def chat_rights(db: AsyncSession, user: User, project: Project) -> ChatRights:
    """What to offer. A right the reader has not is no refused attempt, so nothing goes to the audit log."""

    async def may(permission: Permission) -> bool:
        return await check_permission(user, project.id, permission, db)

    manage = await may(Permission.MANAGE_CONVERSATIONS)
    in_browser = acting_principal.in_browser(user.id)
    return ChatRights(
        manage=manage,
        redact=manage and in_browser,
        hold=in_browser and await may(Permission.MANAGE_PROJECT),
        add_issues=await may(Permission.ADD_ISSUES),
        reports=await may(Permission.VIEW_ISSUES),
    )


def render(request: Request, template: str, context: dict[str, Any], status_code: int = 200) -> Response:
    response = get_templates().TemplateResponse(request, template, context=context, status_code=status_code)
    response.headers.update(HEADERS)
    return response


def nav(user: User, project: Project) -> dict[str, Any]:
    return {"user": user, "project": project, "active_project": project, "active_page": "conversations"}
