"""Project settings only a person may switch on, and the audit of every change to them.

Two settings widen what agents may do or what the graph shows: ``ai_agent_confirm``
(``provenance``: an agent's confirmation of a link counts) and
``graph_people_edges``. The latter decides whether the link graph names the people who wrote,
commented on, edited or logged time on the project's items
(``entity_link_people``): a privacy switch, off unless set. So:

- only a person signed in may widen it (add a value): through an API key that
  is 403 ``api_key_not_allowed``, as for ``ai_agent_confirm``, so an agent can
  never make the graph start naming people. Narrowing it (or clearing it)
  through a key stays allowed;
- every change is a security audit event (``project_people_edges_changed``,
  details: ``project_key``, ``old``, ``new``).

``search_impressions`` decides whether searches store which of the project's
items they returned (``specivo.services.search_impressions``): personal data,
so a key may not make a project start storing them (the effective value going
from off to on, counting a change of visibility in the same update), and every
change of the choice is audited (``project_search_impressions_changed``).

``speech`` decides whether meeting recordings may go to the speech service: a
key may not switch it (or its remote vendors and automatic transcription) on,
and every change is audited (``specivo.services.speech.project_settings``).

``conversation_suggestions_auto`` sends new chat messages to the project's AI
provider: the same (``specivo.services.request_suggestion_settings``).

Changing project settings needs ``manage_project`` in the first place
(``PATCH /projects/{key}/``); :func:`refuse_key_privilege_settings` runs before
anything changes, :func:`apply_audited_settings` writes the settings and audits
both switches.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from specivo.services import acting_principal, conversation_retention, request_suggestion_settings
from specivo.services.cross_project_suggestions import audit_opt_in, project_opted_in
from specivo.services.entity_link_people import people_edge_values
from specivo.services.key_access_widening import refuse_key_widening_access
from specivo.services.mail_reply_settings import PROJECT_REPLY_BY_EMAIL, project_reply_by_email
from specivo.services.provenance import agent_confirm_allowed, refuse_key_enabling_agent_confirm
from specivo.services.search_impressions import project_allows, project_setting
from specivo.services.speech import project_settings as speech_settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.project import ProjectUpdate


def refuse_key_privilege_settings(actor: User | None, project: Project, data: ProjectUpdate) -> None:
    """Refuse an API key letting agents confirm links, widening the people edges or making the project public."""
    refuse_key_enabling_agent_confirm(actor, enabling=data.ai_agent_confirm is True)
    refuse_key_widening_people_edges(actor, project.settings, data.graph_people_edges)
    refuse_key_widening_access(actor, widening=data.is_public is True and not project.is_public)
    refuse_key_widening_impressions(actor, project, data)
    speech_settings.refuse_key_widening(actor, project, data.speech)
    request_suggestion_settings.refuse_key_enabling(actor, project.settings, data)


def refuse_key_widening_impressions(actor: User | None, project: Project, data: ProjectUpdate) -> None:
    """A key making the project start storing search impressions is 403 ``api_key_not_allowed``."""
    from specivo.core.exceptions import AppError
    from specivo.services.search_impressions import PROJECT_SETTING_KEY

    if actor is None:
        return
    settings = dict(project.settings or {})
    if "search_impressions" in data.model_fields_set:
        settings[PROJECT_SETTING_KEY] = data.search_impressions
    is_public = project.is_public if data.is_public is None else data.is_public
    if project_allows(project.is_public, project.settings) or not project_allows(is_public, settings):
        return
    principal = acting_principal.principal_for(actor.id)
    if principal is not None and principal.api_key_id is not None:
        raise AppError(
            code="api_key_not_allowed",
            message="An API key cannot make a project store search impressions; sign in to change this setting",
            status_code=403,
        )


async def apply_audited_settings(
    session: AsyncSession, project: Project, changes: dict[str, Any], actor: User | None, request: Any = None
) -> None:
    """Write *changes* into ``project.settings`` and audit the agent and privacy switches among them."""
    from specivo.services.link_review import audit_agent_confirm_setting

    if actor is not None:
        await conversation_retention.refuse_shortening(session, project, changes, actor)
    agents_confirmed = agent_confirm_allowed(project.settings)
    people = people_edge_values(project.settings)
    impressions = project_setting(project.settings)
    cross_suggestions = project_opted_in(project.settings)
    speech = speech_settings.settings_of(project)
    reply_by_email = project_reply_by_email(project.settings)
    kept_days = conversation_retention.retention_days(project.settings)
    suggests = request_suggestion_settings.suggests_by_itself(project.settings)
    # Reassign a new dict so SQLAlchemy marks the JSONB column dirty.
    settings = {**(project.settings or {}), **changes}
    if PROJECT_REPLY_BY_EMAIL in changes and settings[PROJECT_REPLY_BY_EMAIL] is None:
        settings.pop(PROJECT_REPLY_BY_EMAIL)
    project.settings = settings
    await audit_agent_confirm_setting(session, project, agents_confirmed, actor, request)
    await audit_people_edges_setting(session, project, people, actor, request)
    await audit_search_impressions_setting(session, project, impressions, actor, request)
    await audit_opt_in(
        session, cross_suggestions, project_opted_in(project.settings), actor, project=project, request=request
    )
    await speech_settings.audit_change(session, project, speech, actor, request)
    await audit_reply_by_email_setting(session, project, reply_by_email, actor, request)
    await conversation_retention.audit_setting(session, project, kept_days, actor, request)
    await request_suggestion_settings.audit_change(session, project, suggests, actor, request)


def refuse_key_widening_people_edges(
    actor: User | None, settings: dict[str, Any] | None, new: Sequence[str] | None
) -> None:
    """A key adding a value to ``graph_people_edges`` is 403 ``api_key_not_allowed``; removing one is fine."""
    from specivo.core.exceptions import AppError

    if new is None or actor is None:
        return
    if not set(new) - set(people_edge_values(settings)):
        return
    principal = acting_principal.principal_for(actor.id)
    if principal is not None and principal.api_key_id is not None:
        raise AppError(
            code="api_key_not_allowed",
            message="An API key cannot switch on people edges in the link graph; sign in to change this setting",
            status_code=403,
        )


async def audit_people_edges_setting(
    session: AsyncSession, project: Project, old: tuple[str, ...], actor: User | None, request: Any = None
) -> None:
    """Audit a change of the project's ``graph_people_edges`` (whether the link graph names people)."""
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    new = people_edge_values(project.settings)
    if new == old:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.PROJECT_PEOPLE_EDGES_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project",
        resource_id=project.id,
        project_id=project.id,
        details={"project_key": project.key, "old": list(old), "new": list(new)},
        request=request,
    )


async def audit_search_impressions_setting(
    session: AsyncSession, project: Project, old: bool | None, actor: User | None, request: Any = None
) -> None:
    """Audit a change of the project's ``search_impressions`` choice (``null``: follow the visibility)."""
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    new = project_setting(project.settings)
    if new == old:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.PROJECT_SEARCH_IMPRESSIONS_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project",
        resource_id=project.id,
        project_id=project.id,
        details={
            "project_key": project.key,
            "old": old,
            "new": new,
            "effective": project_allows(project.is_public, project.settings),
        },
        request=request,
    )


async def audit_reply_by_email_setting(
    session: AsyncSession, project: Project, old: bool | None, actor: User | None, request: Any = None
) -> None:
    """Audit changes to the project's choice, including restoring the instance default."""
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    new = project_reply_by_email(project.settings)
    if new == old:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.PROJECT_REPLY_BY_EMAIL_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project",
        resource_id=project.id,
        project_id=project.id,
        details={"project_key": project.key, "old": old, "new": new},
        request=request,
    )
