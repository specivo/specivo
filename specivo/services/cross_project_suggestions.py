"""Opt-in policy, scope checks and audit for cross-project link suggestions."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import SIMILAR_LINKS_MAX_PEERS
from specivo.models.issue import Issue
from specivo.models.link_suggestion import STATUS_SUGGESTED, EntitySuggestion
from specivo.models.project import Project
from specivo.models.setting import Setting
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services import link_suggestion_policy as policy
from specivo.services.link_suggestion_policy import SuggestionMethod
from specivo.services.settings_service import lock_settings_writes

SETTING = "similar_links_cross_project"


def project_opted_in(settings: dict[str, Any] | None) -> bool:
    return (settings or {}).get(SETTING) is True


def _opted_projects() -> Select[int]:
    return select(Project.id).where(Project.settings[SETTING].as_boolean().is_(True))


def instance_enabled() -> ColumnElement[bool]:
    return select(Setting.key).where(Setting.key == SETTING, Setting.value == "true").exists()


def _cross_allowed() -> ColumnElement[bool]:
    return and_(
        instance_enabled(),
        EntitySuggestion.project_id.in_(_opted_projects()),
        EntitySuggestion.target_project_id.in_(_opted_projects()),
    )


def visible_scope() -> ColumnElement[bool]:
    """Both stored project IDs must agree with the live items, including after a move."""
    same_project = EntitySuggestion.project_id == EntitySuggestion.target_project_id
    return and_(
        or_(same_project, _cross_allowed()),
        _still_in_project(
            EntitySuggestion.source_issue_id, EntitySuggestion.source_wiki_page_id, EntitySuggestion.project_id
        ),
        _still_in_project(
            EntitySuggestion.target_issue_id, EntitySuggestion.target_wiki_page_id, EntitySuggestion.target_project_id
        ),
    )


async def readable_ids(session: AsyncSession, rows: Sequence[EntitySuggestion], model_id: int | None) -> set[int]:
    project_ids = {project for row in rows for project in (row.project_id, row.target_project_id)}
    methods = await policy.methods_for_projects(session, project_ids, model_id)
    return {
        row.id
        for row in rows
        if methods.get(row.project_id) == methods.get(row.target_project_id)
        and policy.matches(row, methods.get(row.project_id))
    }


def _still_in_project(issue_id: Any, page_id: Any, project_id: Any) -> ColumnElement[bool]:
    return or_(
        select(Issue.id).where(Issue.id == issue_id, Issue.project_id == project_id).exists(),
        select(WikiPage.id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(WikiPage.id == page_id, Wiki.project_id == project_id)
        .exists(),
    )


async def prune_disabled(session: AsyncSession, project_id: int) -> None:
    """Remove pending suggestions involving a project that no longer has bilateral opt-in."""
    await session.execute(
        delete(EntitySuggestion)
        .where(
            EntitySuggestion.status == STATUS_SUGGESTED,
            EntitySuggestion.project_id != EntitySuggestion.target_project_id,
            or_(EntitySuggestion.project_id == project_id, EntitySuggestion.target_project_id == project_id),
            ~_cross_allowed(),
        )
        .execution_options(synchronize_session=False)
    )


async def peer_projects(session: AsyncSession, project_id: int, method: SuggestionMethod) -> tuple[int, ...]:
    """Look up eligible peers using the same suggestion method."""
    opted = _opted_projects()
    can_cross = opted.where(Project.id == project_id).exists().correlate(None) & instance_enabled()
    if method.name == "off" or not await session.scalar(select(can_cross)):
        return ()
    model_id = method.model_id if method.model_id is not None else await policy.active_model_id(session)
    peers = await session.scalars(
        opted.where(Project.id != project_id, policy.effective_mode(model_id) == method.name)
        .order_by(Project.id)
        .limit(SIMILAR_LINKS_MAX_PEERS)
    )
    return tuple(peers)


async def set_instance_opt_in(session: AsyncSession, enabled: bool, actor: User, request: Any = None) -> None:
    """Save and audit a real change, serializing concurrent edits of the instance setting."""
    await lock_settings_writes(session)
    await session.execute(insert(Setting).values(key=SETTING, value="false").on_conflict_do_nothing())
    old = await session.scalar(select(Setting.value).where(Setting.key == SETTING).with_for_update()) == "true"
    if old == enabled:
        return
    await session.execute(update(Setting).where(Setting.key == SETTING).values(value=str(enabled).lower()))
    await audit_opt_in(session, old, enabled, actor, request=request)


async def audit_opt_in(
    session: AsyncSession,
    old: bool,
    enabled: bool,
    actor: User | None,
    *,
    project: Project | None = None,
    request: Any = None,
) -> None:
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    if old == enabled:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.CROSS_PROJECT_SUGGESTIONS_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project" if project else "setting",
        resource_id=project.id if project else None,
        project_id=project.id if project else None,
        details={"setting": SETTING, "old": old, "new": enabled},
        request=request,
    )
