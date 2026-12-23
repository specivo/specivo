"""The project setting ``speech``: read it, refuse an API key widening it, audit every change.

The object decides whether the project's meeting recordings may leave the
instance (``SpeechProjectSettings``). Changing it needs ``manage_project``
(``PATCH /projects/{key}/``), like every project setting. Like the other
privacy switches (``project_privacy_settings``), only a person signed in may
widen it: through an API key, switching ``enabled``, ``allow_remote_vendors``
or ``auto_transcribe`` on is 403 ``api_key_not_allowed``, so an agent can
never start sending recordings out; switching them off through a key is fine.
Every change is audited as ``project_speech_settings_changed`` (the old and
new object; no meeting data).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.schemas.speech_jobs import SpeechProjectSettings
from specivo.services import acting_principal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

#: The switches only a person may turn on.
_WIDENING = ("enabled", "allow_remote_vendors", "auto_transcribe")


def settings_of(project: Project) -> SpeechProjectSettings:
    """The project's speech settings in effect (defaults, all off, when none are stored)."""
    return SpeechProjectSettings.from_project_settings(project.settings)


def refuse_key_widening(actor: User | None, project: Project, new: SpeechProjectSettings | None) -> None:
    """403 ``api_key_not_allowed`` when an API key turns one of the speech switches on."""
    if new is None or actor is None:
        return
    old = settings_of(project)
    widened = any(getattr(new, name) and not getattr(old, name) for name in _WIDENING)
    # Deleting the original after a conversion is a person's choice too.
    destructive = new.playback_copy == "replace_original" and old.playback_copy != "replace_original"
    if not (widened or destructive):
        return
    if acting_principal.through_key_or_token(actor.id):
        raise AppError(
            code="api_key_not_allowed",
            message=_(
                "An API key cannot let a project send recordings to the speech service or delete originals; "
                "sign in to change this"
            ),
            status_code=403,
        )


async def audit_change(
    session: AsyncSession, project: Project, old: SpeechProjectSettings, actor: User | None, request: Any = None
) -> None:
    """Audit a change of the project's speech settings (``project_speech_settings_changed``)."""
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    new = settings_of(project)
    if new == old:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.PROJECT_SPEECH_SETTINGS_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project",
        resource_id=project.id,
        project_id=project.id,
        details={"project_key": project.key, "old": old.model_dump(), "new": new.model_dump()},
        request=request,
    )
