"""Whether a recurring pattern's issues may be created now, asked before each generation run.

:func:`check` returns the :class:`Refusal` that stops a run, or None, and
:func:`report` logs and audits a run that skipped occurrences because of
one. The generator (``recurring_generation``) records the skips.

The author
    Active, and holding ``add_issues`` in the project (and, for a pattern
    whose privacy differs from its tracker's default, ``set_issues_private``)
    by the rules of ``acting_principal.account_holds``: an administrator
    passes without a membership, an administrator agent working for a person
    only while that person is an active administrator. Refusals:
    ``author_inactive`` and ``author_not_permitted``, audited as
    ``recurring_author_refused``.

The author's person
    For an agent working for a person, that person too
    (``acting_principal.person_refusal``, the same two permissions), asked
    before the agent's own roles so the reason names the person. Refusals:
    ``on_behalf_of_inactive`` and ``on_behalf_of_not_permitted``, audited as
    the agent's ``on_behalf_of_refused`` (throttled).

The last writer's person
    A split makes the caller the new series' author, but a plain update keeps
    the author and records the caller as ``last_written_by_id``. When that
    last writer is an agent working for a person and is not the author, each
    run also asks that person, by the same rule as the author's person, after
    the author's checks passed. A refusal has the same ``on_behalf_of_*``
    reasons and is audited as the writer's ``on_behalf_of_refused``. The
    writer agent's own state is not asked: the issues are written as the
    author, and the writer's say came from its person. When a person or the
    author saves the pattern again, they become the last writer and the
    extra check goes away. An occurrence override counts as a save (it adds
    content); a skip does not (it only removes some).

    The person is the one the writer works for at the run, read afresh, as
    for an agent author (``acting_principal.as_account``): reassigning the
    agent moves the check to its new person, making it autonomous drops it.
    Both are administrator actions; whether a series should keep the person
    it was saved for is a separate question for agent authors and writers
    alike.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project
from specivo.models.recurrence_exception import REASON_AUTHOR_INACTIVE, REASON_AUTHOR_NOT_PERMITTED
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.services import acting_principal, issue_privacy
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

#: The refusals that name a permission in ``RecurrenceException.missing_permission``.
_NOT_PERMITTED = frozenset({acting_principal.CODE_NOT_PERMITTED, REASON_AUTHOR_NOT_PERMITTED})
#: The refusals of the author itself (the others are of the person an agent works for).
_AUTHOR_REFUSALS = frozenset({REASON_AUTHOR_INACTIVE, REASON_AUTHOR_NOT_PERMITTED})


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a pattern's issues may not be created now."""

    #: The skip reason: ``author_*`` or ``on_behalf_of_*``.
    code: str
    #: The permission lacking, for a ``*_not_permitted`` code.
    permission: Permission = Permission.ADD_ISSUES
    #: For a person's refusal: the agent working for them (the author or the last writer) and its principal.
    agent: tuple[User, acting_principal.ActingPrincipal] | None = None

    @property
    def missing_permission(self) -> str | None:
        """The permission a skip names (``RecurrenceException.missing_permission``), or None."""
        return self.permission.value if self.code in _NOT_PERMITTED else None


async def check(
    session: AsyncSession,
    pattern: RecurringPattern,
    project: Project,
    author: User,
    principal: acting_principal.ActingPrincipal | None,
) -> Refusal | None:
    """Why *pattern*'s issues may not be created now, or None: the author first, then the last writer's person.

    Runs under the author's principal (*principal*, None for a person).
    """
    refusal = await _check_author(session, pattern, project.id, author, principal)
    if refusal is None:
        refusal = await _check_last_writer(session, pattern, project.id, author.id)
    return refusal


async def _check_author(
    session: AsyncSession,
    pattern: RecurringPattern,
    project_id: int,
    author: User,
    principal: acting_principal.ActingPrincipal | None,
) -> Refusal | None:
    """The refusal of the author, or of an agent author's person, or None.

    In this order, so the reason names the first cause: the author is not
    active; the person an agent works for is refused (:func:`_check_person`);
    the author does not hold the permissions of :func:`_author_permissions`
    (an administrator holds both, by the rule of
    ``acting_principal.account_holds_admin``). Runs under the author's
    principal, so an administrator agent working for a person who is not an
    administrator is judged by its own roles.
    """
    if author.status != "active" or author.is_system_principal:
        return Refusal(REASON_AUTHOR_INACTIVE)
    if principal is not None and principal.acts_for_someone_else:
        refusal = await _check_person(session, pattern, project_id, author, principal)
        if refusal is not None:
            return refusal
    # Asked separately from ``check_permission``: it reads an agent's person afresh, so an administrator
    # agent counts as one only while its person is an active administrator, also for an autonomous run.
    if await acting_principal.account_holds_admin(session, author):
        return None
    for permission in await _author_permissions(session, pattern):
        if not await check_permission(author, project_id, permission, session):
            return Refusal(REASON_AUTHOR_NOT_PERMITTED, permission)
    return None


async def _author_permissions(session: AsyncSession, pattern: RecurringPattern) -> list[Permission]:
    """What the issues of *pattern* need: ``add_issues``, and ``set_issues_private`` when needed.

    The privacy is needed when the pattern's differs from its tracker's
    default, read now (the tracker's default may have changed since the save).
    """
    if pattern.is_private == await issue_privacy.private_by_default(session, pattern.template_tracker_id):
        return [Permission.ADD_ISSUES]
    return [Permission.ADD_ISSUES, Permission.SET_ISSUES_PRIVATE]


async def _check_person(
    session: AsyncSession,
    pattern: RecurringPattern,
    project_id: int,
    agent: User,
    principal: acting_principal.ActingPrincipal,
) -> Refusal | None:
    """The refusal of the person *agent* works for, or None.

    The person must be active and hold the permissions of
    :func:`_author_permissions` in the project (``set_issues_private`` is
    the check the save made, asked again: the person may have lost it since).
    Called only for an agent working for a person (the author or the last
    writer), under *principal*, its current principal.
    """
    for permission in await _author_permissions(session, pattern):
        code = await acting_principal.person_refusal(session, agent, permission, project_id)
        if code is not None:
            return Refusal(code, permission, (agent, principal))
    return None


async def _check_last_writer(
    session: AsyncSession, pattern: RecurringPattern, project_id: int, author_id: int
) -> Refusal | None:
    """The refusal of the last writer's person, when the last writer is an agent working for one, or None.

    Only for a last writer other than the author (module docstring); the
    writer is read afresh, so a change of the person it works for counts at once.
    """
    writer_id = pattern.last_written_by_id
    if writer_id is None or writer_id == author_id:
        return None
    writer = await session.get(User, writer_id, populate_existing=True)
    if writer is None:
        return None
    with acting_principal.as_account(writer) as principal:
        if principal is None or not principal.acts_for_someone_else:
            return None
        return await _check_person(session, pattern, project_id, writer, principal)


async def report(
    session: AsyncSession,
    pattern: RecurringPattern,
    project: Project,
    author: User,
    refusal: Refusal,
    skipped: int,
) -> None:
    """Log and audit a run that skipped *skipped* occurrences because of *refusal*.

    The author's own refusal is audited as ``recurring_author_refused``,
    one row per run (a run skips only occurrences not skipped before);
    a person's as ``on_behalf_of_refused`` of the agent working for them
    (the author or the last writer), throttled.
    """
    if refusal.code in _AUTHOR_REFUSALS:
        await _report_author_refusal(session, pattern, project, author, refusal, skipped)
        return
    if refusal.agent is None:  # a person's refusal comes only from ``_check_person``, which names the agent
        raise RuntimeError(f"refusal {refusal.code} without the agent it was made for")
    agent, principal = refusal.agent
    logger.warning(
        "Recurring pattern %d: the person agent %d works for lacks %s in project %d (%s); skipped %d occurrence(s)",
        pattern.id,
        agent.id,
        refusal.permission.value,
        project.id,
        refusal.code,
        skipped,
    )
    await acting_principal.audit_refusal(session, agent, principal, refusal.permission, project.id, refusal.code)


async def _report_author_refusal(
    session: AsyncSession, pattern: RecurringPattern, project: Project, author: User, refusal: Refusal, skipped: int
) -> None:
    """Log and audit (``recurring_author_refused``) a run refused because of its author."""
    logger.warning(
        "Recurring pattern %d: its author %d may not create issues in project %d (%s); skipped %d occurrence(s)",
        pattern.id,
        author.id,
        project.id,
        refusal.code,
        skipped,
    )
    await SecurityAuditService().log_event(
        session,
        AuditEvent.RECURRING_AUTHOR_REFUSED,
        user_id=author.id,
        resource_type="recurring_pattern",
        resource_id=pattern.id,
        project_id=project.id,
        permission=refusal.missing_permission,
        details={"reason": refusal.code, "skipped": skipped},
    )
