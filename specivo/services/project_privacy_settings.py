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

Changing project settings needs ``manage_project`` in the first place
(``PATCH /projects/{key}/``); :func:`refuse_key_privilege_settings` runs before
anything changes, :func:`apply_audited_settings` writes the settings and audits
both switches.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from specivo.services import acting_principal
from specivo.services.entity_link_people import people_edge_values
from specivo.services.key_access_widening import refuse_key_widening_access
from specivo.services.provenance import agent_confirm_allowed, refuse_key_enabling_agent_confirm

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


async def apply_audited_settings(
    session: AsyncSession, project: Project, changes: dict[str, Any], actor: User | None, request: Any = None
) -> None:
    """Write *changes* into ``project.settings`` and audit the agent and privacy switches among them."""
    from specivo.services.link_review import audit_agent_confirm_setting

    agents_confirmed = agent_confirm_allowed(project.settings)
    people = people_edge_values(project.settings)
    # Reassign a new dict so SQLAlchemy marks the JSONB column dirty.
    project.settings = {**(project.settings or {}), **changes}
    await audit_agent_confirm_setting(session, project, agents_confirmed, actor, request)
    await audit_people_edges_setting(session, project, people, actor, request)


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
