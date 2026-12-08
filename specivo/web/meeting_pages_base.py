"""What the meeting pages and the meeting series pages share: rendering, the navigation, the default zone, saving.

Every answer of these pages is ``private, no-store``: meetings and their
transcripts are private.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from zoneinfo import available_timezones

from specivo.core.exceptions import AppError
from specivo.services.permission_service import Permission, check_permission
from specivo.services.settings_service import SettingsService
from specivo.web.deps import get_templates
from specivo.web.meeting_form import FormError

if TYPE_CHECKING:
    from fastapi import Request
    from fastapi.responses import Response
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

HEADERS = {"Cache-Control": "private, no-store"}
#: Every IANA zone, sorted once: the zone fields' suggestions.
TIMEZONES = sorted(available_timezones())

_settings = SettingsService()


async def can_manage(db: AsyncSession, user: User, project: Project, request: Request) -> bool:
    """Whether *user* may create, edit and attach meetings in *project* (the pages hide the controls otherwise)."""
    return await check_permission(user, project.id, Permission.MANAGE_MEETINGS, db, request)


def render(request: Request, template: str, context: dict[str, Any], status_code: int = 200) -> Response:
    response = get_templates().TemplateResponse(request, template, context=context, status_code=status_code)
    response.headers.update(HEADERS)
    return response


def nav(user: User, project: Project) -> dict[str, Any]:
    return {
        "user": user,
        "project": project,
        "active_project": project,
        "active_page": "meetings",
        "meetings_nav": True,
    }


async def default_zone(db: AsyncSession, user: User) -> str:
    """A new meeting's or series' zone: the reader's own, else the instance default, else UTC."""
    if user.timezone and user.timezone != "UTC":
        return user.timezone
    return str((await _settings.get_all(db)).get("default_timezone") or "UTC")


async def save[T](
    db: AsyncSession, write: Callable[[], Awaitable[T]], errors: Callable[[AppError], dict[str, str]]
) -> T:
    """Run *write* in a savepoint, so a refusal leaves nothing of it behind; a refusal becomes a :class:`FormError`.

    403 and 404 go on as they are; *errors* turns any other refusal into the form's errors.
    """
    try:
        async with db.begin_nested():
            return await write()
    except FormError:
        raise
    except AppError as exc:
        if exc.status_code in (403, 404):
            raise
        raise FormError(errors(exc)) from None
