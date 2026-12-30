"""Who may destroy what a redaction keeps: the one check of a purge, and of deleting a message or chat that has one."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.services.transcript_redaction import can_see_redacted
from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

CODE_API_KEY_NOT_ALLOWED = "api_key_not_allowed"


def api_key_not_allowed(message: str) -> AppError:
    return AppError(code=CODE_API_KEY_NOT_ALLOWED, message=message, status_code=403)


async def require_purge(session: AsyncSession, actor: User, project_id: int) -> None:
    """403 unless *actor* is a global or project administrator signed in in a browser.

    Called under the conversation's row lock. The answer says only what every
    reader of the conversation sees anyway: that something is hidden.
    """
    if not ports.access().in_browser(actor):
        raise api_key_not_allowed(
            _("Only a person signed in in a browser can purge redacted text; API keys and login tokens cannot.")
        )
    if not await can_see_redacted(session, actor, project_id):
        raise PermissionDeniedError(_("Only a global or project administrator can purge redacted text."))
