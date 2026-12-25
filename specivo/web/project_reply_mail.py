"""Project settings → General → Replies by e-mail: what the switch shows."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project
from specivo.services.inbound_mail.settings import load_mail_in_settings
from specivo.services.mail_reply_settings import project_reply_by_email


async def reply_by_email_context(db: AsyncSession, project: Project) -> dict[str, Any]:
    """``reply_by_email``: the project's choice (``follow``, ``on``, ``off``), the instance default and state."""
    values = await load_mail_in_settings(db)
    choice = project_reply_by_email(project.settings)
    return {
        "reply_by_email": {
            "choice": "follow" if choice is None else ("on" if choice else "off"),
            "instance_default": values.reply_project_default,
            "instance_on": values.enabled and values.reply_enabled,
        }
    }
