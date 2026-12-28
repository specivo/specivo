"""The project setting ``conversation_suggestions_auto``: ask the project's model after new chat messages.

Off unless switched on, which needs the project's AI provider. It sends what
clients write to that provider without anybody asking each time, so only a
person signed in switches it on (through an API key or login token 403
``api_key_not_allowed``; off is allowed), and each change is audited. The runs
are made in the name of who switched it on (:data:`ENABLED_BY_SETTING`): their
AI usage is that person's, and only chats that person may open are read.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.services import acting_principal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.project import ProjectUpdate

AUTO_SETTING = "conversation_suggestions_auto"
ENABLED_BY_SETTING = "conversation_suggestions_enabled_by"


def suggests_by_itself(settings: Mapping[str, Any] | None) -> bool:
    return (settings or {}).get(AUTO_SETTING) is True


def refuse_key_enabling(actor: User | None, settings: Mapping[str, Any] | None, data: ProjectUpdate) -> None:
    if actor is None or not data.conversation_suggestions_auto or suggests_by_itself(settings):
        return
    if acting_principal.through_key_or_token(actor.id):
        raise AppError(
            code="api_key_not_allowed",
            message=_(
                "An API key or login token cannot switch on automatic suggestions; sign in to change this setting"
            ),
            status_code=403,
        )


async def settings_change(
    session: AsyncSession, project: Project, data: ProjectUpdate, actor: User | None
) -> dict[str, Any]:
    """The ``project.settings`` entries this update replaces."""
    from specivo.services.ai_provider_service import AiProviderService

    wanted = data.conversation_suggestions_auto
    if wanted is None or wanted == suggests_by_itself(project.settings):
        return {}
    if not wanted:
        return {AUTO_SETTING: False}
    if actor is None or await AiProviderService().get(session, project.id) is None:
        raise ValidationError(
            _("Suggestions by themselves need an AI provider for this project; an administrator sets one first"),
            field=AUTO_SETTING,
        )
    return {AUTO_SETTING: True, ENABLED_BY_SETTING: actor.id}


async def audit_change(
    session: AsyncSession, project: Project, old: bool, actor: User | None, request: Any = None
) -> None:
    from specivo.services.meeting_service import principal_details
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    new = suggests_by_itself(project.settings)
    if new == old:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.PROJECT_CONVERSATION_SUGGESTIONS_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project",
        resource_id=project.id,
        project_id=project.id,
        details={"project_key": project.key, "old": old, "new": new, **(principal_details(actor) if actor else {})},
        request=request,
    )
