"""Who writes a recurring pattern: the last writer, the author, and handing a series over.

:func:`record_writer` records the caller of every save as the pattern's last
writer (with the person an agent works for at that moment), and
:func:`audit_non_author_write` audits a save by someone other than the
author (``recurring_pattern_written_by_other``: an update, an occurrence
override or a split), so every writer of a series stays in the audit trail,
not only the latest one ``last_written_by_id`` keeps.

Taking a series over (``RecurringPatternService.take_over``, the REST
endpoint, the MCP tool and the web page's **Take over** button):
:func:`require_authorship` asks what an author needs, :func:`make_author`
moves the authorship, audits it (``recurring_pattern_taken_over``) and tells
the previous author (:func:`notify_previous_author`).

A take-over refused for the caller's own ``add_issues`` or
``set_issues_private`` is audited as ``access_denied`` on the pattern,
throttled (``audit_throttle``, written apart from the refused transaction).
The same refusal for the person an agent works for is audited by the "on
behalf of" guard (``on_behalf_of_refused``).
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.notification import NotificationCategory, NotificationKind, NotificationReason
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.services import acting_principal, agent_write_guard, audit_throttle, issue_privacy, recurring_refusal
from specivo.services.notification_preferences import resolve_channels
from specivo.services.notification_writer import RowSpec, agent_filter_allows, is_automation, store
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.workflow_service import WorkflowService

logger = logging.getLogger(__name__)
_WORKFLOW = WorkflowService()

#: The ``subject`` type of the notification about a taken-over pattern.
SUBJECT_TYPE = "recurring_pattern"


def record_writer(pattern: RecurringPattern, actor: User) -> None:
    """Record *actor* as *pattern*'s last writer, with the person it works for now.

    The person recorded for the author is left alone: only an update by the
    author itself, a take-over, a create or a split changes it.
    """
    pattern.last_written_by_id = actor.id
    pattern.last_writer_person_id = acting_principal.account_person_id(actor)


async def audit_non_author_write(
    session: AsyncSession, pattern: RecurringPattern, actor: User, action: str, **extra: Any
) -> None:
    """Audit *action* (``update``, ``override``, ``split``, ``skip``, ``delete``) on *pattern* by a non-author *actor*.

    ``recurring_pattern_written_by_other``: ``user_id`` the writer,
    ``resource_id`` the pattern; ``details``: ``action``, ``author_id``,
    ``author_person_id``, ``on_behalf_of`` (the person the writer works for,
    if an agent) and *extra*. Written with the save, so a refused save
    leaves none.
    """
    if actor.id == pattern.author_id:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.RECURRING_PATTERN_WRITTEN_BY_OTHER,
        user_id=actor.id,
        resource_type="recurring_pattern",
        resource_id=pattern.id,
        project_id=pattern.project_id,
        details={
            "action": action,
            "author_id": pattern.author_id,
            "author_person_id": pattern.author_person_id,
            "on_behalf_of": acting_principal.account_person_id(actor),
            **extra,
        },
    )


async def require_authorship(session: AsyncSession, project: Project, pattern: RecurringPattern, actor: User) -> None:
    """What *actor* must hold to become *pattern*'s author (403 otherwise).

    ``add_issues`` in the project, and ``set_issues_private`` when the
    pattern's privacy differs from its tracker's default: the caller's own
    (refusal audited as ``access_denied``), then, for an agent working for a
    person, the person's (the "on behalf of" guard, audited by it). Then the
    template status, by the workflow (``WorkflowService.check_template_status``).
    """
    await _require_own(session, project, pattern, actor, Permission.ADD_ISSUES)
    await agent_write_guard.require_in_project(session, actor, Permission.ADD_ISSUES, project.id)
    if pattern.is_private != await issue_privacy.private_by_default(session, pattern.template_tracker_id):
        await _require_own(session, project, pattern, actor, Permission.SET_ISSUES_PRIVATE)
        await agent_write_guard.issue_privacy(session, actor, project.id)
    await _WORKFLOW.check_template_status(
        session, project.id, pattern.template_tracker_id, pattern.template_status_id, actor
    )


async def _require_own(
    session: AsyncSession, project: Project, pattern: RecurringPattern, actor: User, permission: Permission
) -> None:
    """Refuse (403) and audit (``access_denied``) a take-over by *actor* without *permission* of their own."""
    if await check_permission(actor, project.id, permission, session):
        return
    principal = acting_principal.principal_for(actor.id)
    key_id = principal.api_key_id if principal is not None else None
    await audit_throttle.write(
        session,
        f"{AuditEvent.ACCESS_DENIED}:recurring_take_over:{actor.id}:{key_id or '-'}:{pattern.id}:{permission}",
        AuditEvent.ACCESS_DENIED,
        user_id=actor.id,
        project_id=project.id,
        permission=str(permission),
        resource_type="recurring_pattern",
        resource_id=pattern.id,
        details={"action": "take_over", "author_id": pattern.author_id, "api_key_id": key_id},
    )
    if permission == Permission.ADD_ISSUES:
        raise PermissionDeniedError(_("You may not add issues in this project, so you cannot author its series"))
    raise PermissionDeniedError(_("You may not make issues private, so you cannot author this series"))


async def already_authored(session: AsyncSession, pattern: RecurringPattern, actor: User) -> bool:
    """Whether a take-over by *actor* would change nothing.

    True when *actor* is the author, recorded for the person it works for
    now, and the last writer is not an agent stopped by a reassignment
    (``last_writer_reassigned``), which the take-over would clear.
    """
    if pattern.author_id != actor.id or pattern.author_person_id != acting_principal.account_person_id(actor):
        return False
    return not await recurring_refusal.last_writer_reassigned(session, pattern)


async def make_author(session: AsyncSession, project: Project, pattern: RecurringPattern, actor: User) -> None:
    """Make *actor* the author and last writer of *pattern*, for its current person; audited, previous author told.

    The caller checked *actor*'s author rights. The change is flushed
    before the notification, so a save that raced the take-over fails here
    (``StaleDataError``, a 409 for the caller) and not inside it.
    Audited as ``recurring_pattern_taken_over`` with the previous author and
    the person recorded for them; a previous author other than *actor* gets
    a notification (:func:`notify_previous_author`).
    """
    previous, previous_person = pattern.author_id, pattern.author_person_id
    pattern.author_id = actor.id
    pattern.author_person_id = acting_principal.account_person_id(actor)
    record_writer(pattern, actor)
    await SecurityAuditService().log_event(
        session,
        AuditEvent.RECURRING_PATTERN_TAKEN_OVER,
        user_id=actor.id,
        resource_type="recurring_pattern",
        resource_id=pattern.id,
        project_id=project.id,
        details={"previous_author_id": previous, "previous_author_person_id": previous_person},
    )
    logger.info(
        "Recurring pattern %d: author %d (for %s) handed over to %d (for %s)",
        pattern.id,
        previous,
        previous_person,
        actor.id,
        pattern.author_person_id,
    )
    await session.flush()
    if previous != actor.id:
        await notify_previous_author(session, project, pattern, previous, actor)


async def notify_previous_author(
    session: AsyncSession, project: Project, pattern: RecurringPattern, previous_id: int, actor: User
) -> None:
    """Tell *previous_id* that *actor* took *pattern* over: one in-app ``system`` row about the pattern.

    Only an active previous author who may still see the pattern
    (``pattern_visibility``) and wants ``system`` notifications in the app
    gets it; an automation's take-over follows their ``agent_activity``.
    The row stores the pattern and the new author (its actor) as ids, never
    text; it is rendered for the reader when read (``notification_render``).
    It is not mailed. Never raises for a rule problem (logged); a database
    or ORM error (``SQLAlchemyError``, a ``StaleDataError`` from an autoflush
    included) is raised, as the session cannot go on after it.
    """
    try:
        await _notify(session, project, pattern, previous_id, actor)
    except SQLAlchemyError:
        raise
    except Exception:  # a notification never fails the take-over
        logger.exception("Could not notify the previous author of recurring pattern %s", pattern.id)


async def _notify(
    session: AsyncSession, project: Project, pattern: RecurringPattern, previous_id: int, actor: User
) -> None:
    previous = await session.get(User, previous_id)
    if previous is None or previous.status != "active" or not await _sees(session, previous, project, pattern.id):
        return
    category = NotificationCategory.SYSTEM.value
    in_app, _email = (await resolve_channels(session, project.id, {(previous.id, category)}))[(previous.id, category)]
    if not in_app or (is_automation(actor) and not agent_filter_allows(previous, category)):
        return
    row = RowSpec(
        user_id=previous.id,
        kind=NotificationKind.SYSTEM,
        reason=NotificationReason.AUTHOR,
        project_id=project.id,
        issue_id=None,
        journal_id=None,
        actor_id=actor.id,
        at=utcnow(),
        subject=(SUBJECT_TYPE, pattern.id),
    )
    await store(session, [row])


async def _sees(session: AsyncSession, user: User, project: Project, pattern_id: int) -> bool:
    """Whether *user* may see pattern *pattern_id* of *project* now (``pattern_visibility``)."""
    from specivo.services import pattern_visibility

    clause = await pattern_visibility.visible_in_projects_clause(session, user, [project])
    found = await session.execute(select(RecurringPattern.id).where(RecurringPattern.id == pattern_id, clause))
    return found.scalar_one_or_none() is not None


async def writer_names(session: AsyncSession, reader: User, pattern: RecurringPattern) -> dict[str, str | None]:
    """The display names of *pattern*'s ``author`` and ``last_writer`` that *reader* may be shown.

    Each is None when there is none (no last writer, or the author also saved
    it last) or *reader* may not list that user (``visible_users_clause``).
    """
    from specivo.services.user_listing import visible_users_clause

    ids = {pattern.author_id, pattern.last_written_by_id} - {None}
    stmt = select(User.id, User.display_name).where(User.id.in_(ids))
    visible = await visible_users_clause(session, reader)
    if visible is not None:
        stmt = stmt.where(visible)
    names = {int(uid): str(name) for uid, name in (await session.execute(stmt)).all()}
    writer = pattern.last_written_by_id if pattern.last_written_by_id != pattern.author_id else None
    return {"author": names.get(pattern.author_id), "last_writer": names.get(writer) if writer else None}
