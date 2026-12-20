"""Whether a recurring pattern's issues may be created now, asked before each generation run.

:func:`check` returns the :class:`Refusal` that stops a run, or None, and
:func:`report` logs and audits a run that skipped occurrences because of
one. The generator (``recurring_generation``) records the skips.

Issue tracking switched off
    In a project whose issue tracking module is off nobody can see an issue,
    administrators included, so the generator creates none: the run is
    refused with ``issue_tracking_off`` before anything else is asked, and
    each due occurrence is recorded as skipped with it. It is a project
    setting, not a refused access, so it is logged and not audited. The
    series resumes, without the skipped ones, when the module is on again.

The person a save was made for
    A pattern records, when it is saved, the person each agent worked for
    at that moment: ``author_person_id`` for the author (set on create,
    split and take-over, and on an update by the author itself) and
    ``last_writer_person_id`` for the last writer (set wherever
    ``last_written_by_id`` is). NULL for a person or an autonomous agent.
    Generation acts for the recorded person, never for the one an agent
    works for at the run: the history, ``issues.on_behalf_of_id`` and the
    checks below name it. While an agent's current ``works_for_id`` differs
    from what was recorded (an administrator moved it to another person,
    made it autonomous, or gave an autonomous agent a person), the run is
    refused with ``on_behalf_of_reassigned``, audited as the agent's
    ``on_behalf_of_refused`` with its current person as ``works_for``, so
    the issues meant for one person are never created for another. The
    series resumes when the agent works for the recorded person again, when
    the agent updates the pattern again (for an author, a fresh save for its
    current person, checked and audited like a take-over; an occurrence
    override does not count), or when someone takes the series over (the
    author included, which clears a stopped last writer); for a last writer,
    also when a person or the author saves the pattern again.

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
    last writer is an agent and is not the author, each run also checks it,
    after the author's checks passed: that it still works for the person it
    saved the pattern for, and that person, by the same rule as the author's
    person. Its skips record ``last_writer_reassigned``,
    ``last_writer_inactive`` or ``last_writer_not_permitted``, so the
    reason tells a series stopped by the agent that edited it from one
    stopped by its author; the audit row is the writer's
    ``on_behalf_of_refused`` with the ``on_behalf_of_*`` code. The writer agent's
    own state is not asked: the issues are written as the author, and the
    writer's say came from its person. When a person or the author saves the
    pattern again, they become the last writer and the extra check goes
    away. An occurrence override counts as a save (it adds content); a skip
    does not (it only removes some).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project
from specivo.models.recurrence_exception import (
    LAST_WRITER_PREFIX,
    REASON_AUTHOR_INACTIVE,
    REASON_AUTHOR_NOT_PERMITTED,
    REASON_ISSUE_TRACKING_OFF,
    REASON_ON_BEHALF_OF_REASSIGNED,
    REASON_TEMPLATE_STATUS_NOT_ALLOWED,
)
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.services import acting_principal, issue_privacy, issue_read_rule
from specivo.services.agent_write_guard import workflow_allows
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.workflow_service import WorkflowService

logger = logging.getLogger(__name__)

#: The refusals that name a permission in ``RecurrenceException.missing_permission``.
_NOT_PERMITTED = frozenset({acting_principal.CODE_NOT_PERMITTED, REASON_AUTHOR_NOT_PERMITTED})
#: The refusals of the author itself (the others are of the person an agent works for).
_AUTHOR_REFUSALS = frozenset({REASON_AUTHOR_INACTIVE, REASON_AUTHOR_NOT_PERMITTED, REASON_TEMPLATE_STATUS_NOT_ALLOWED})
#: :attr:`Refusal.via` of a refusal that came from the agent that saved the pattern last.
VIA_LAST_WRITER = "last_writer"
VIA_AUTHOR = "author"
_ON_BEHALF_OF_PREFIX = "on_behalf_of_"


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a pattern's issues may not be created now."""

    #: The refusal code recorded on the skip.
    code: str
    #: The permission lacking, for a ``*_not_permitted`` code.
    permission: Permission = Permission.ADD_ISSUES
    #: For a person's refusal or a reassignment: the agent (the author or the last writer) and its principal
    #: (for the person recorded at the save).
    agent: tuple[User, acting_principal.ActingPrincipal] | None = None
    #: Whose check refused: the author's (``author``, also for an agent author's person) or the last writer's.
    via: str = VIA_AUTHOR

    @property
    def skip_reason(self) -> str:
        """The reason a skip records: :attr:`code`, as ``last_writer_*`` for the last writer's refusal."""
        if self.via == VIA_LAST_WRITER and self.code.startswith(_ON_BEHALF_OF_PREFIX):
            return LAST_WRITER_PREFIX + self.code.removeprefix(_ON_BEHALF_OF_PREFIX)
        return self.code

    @property
    def audited_permission(self) -> Permission | None:
        """The permission the audit row names, when the refusal concerns a permission."""
        if self.code in {REASON_ON_BEHALF_OF_REASSIGNED, REASON_TEMPLATE_STATUS_NOT_ALLOWED}:
            return None
        return self.permission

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
    """Why *pattern*'s issues may not be created now, or None: module, author, last writer, then workflow.

    Runs under the author's principal for the person recorded at the save
    (*principal*, from ``acting_principal.as_saved_account``; None for a person).
    """
    if not await issue_read_rule.module_on(session, project.id):
        return Refusal(REASON_ISSUE_TRACKING_OFF)
    refusal = await _check_author(session, pattern, project.id, author, principal)
    if refusal is None:
        refusal = await _check_last_writer(session, pattern, project.id, author.id)
    return refusal or await _check_template_workflow(session, pattern, author, principal)


async def _check_template_workflow(
    session: AsyncSession, pattern: RecurringPattern, author: User, principal: acting_principal.ActingPrincipal | None
) -> Refusal | None:
    """Check the template transition as the author and their recorded person under the run's principal."""
    if pattern.template_status_id is None:
        return None
    write = await WorkflowService().template_write(
        session, pattern.project_id, pattern.template_tracker_id, pattern.template_status_id
    )
    if not await workflow_allows(session, author, write):
        return Refusal(REASON_TEMPLATE_STATUS_NOT_ALLOWED)
    if principal is not None and principal.acts_for_someone_else:
        binding = await acting_principal.read_binding(session, author)
        if binding is None or binding.person is None or not await workflow_allows(session, binding.person, write):
            return Refusal(REASON_TEMPLATE_STATUS_NOT_ALLOWED, agent=(author, principal))
    return None


async def _check_author(
    session: AsyncSession,
    pattern: RecurringPattern,
    project_id: int,
    author: User,
    principal: acting_principal.ActingPrincipal | None,
) -> Refusal | None:
    """The refusal of the author, or of an agent author's person, or None.

    In this order, so the reason names the first cause: the author is not
    active; an agent author works for another person than the one recorded
    at the save (``on_behalf_of_reassigned``); that person is refused
    (:func:`_check_person`);
    the author does not hold the permissions of :func:`_author_permissions`
    (an administrator holds both, by the rule of
    ``acting_principal.account_holds_admin``). Runs under the author's
    principal, so an administrator agent working for a person who is not an
    administrator is judged by its own roles.
    """
    if author.status != "active" or author.is_system_principal:
        return Refusal(REASON_AUTHOR_INACTIVE)
    if principal is not None:
        refusal = await _check_agent(session, pattern, project_id, author, principal, pattern.author_person_id)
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
    """The refusal of the last writer, when it is an agent other than the author, or None.

    The agent must still work for the person recorded at its save
    (``on_behalf_of_reassigned``), and that person, if any, is checked by
    :func:`_check_person` (module docstring). The writer is read afresh, so
    a change of the person it works for counts at once.
    """
    writer_id = pattern.last_written_by_id
    if writer_id is None or writer_id == author_id:
        return None
    writer = await session.get(User, writer_id, populate_existing=True)
    if writer is None:
        return None
    with acting_principal.as_saved_account(writer, pattern.last_writer_person_id) as principal:
        if principal is None:
            return None
        refusal = await _check_agent(session, pattern, project_id, writer, principal, pattern.last_writer_person_id)
    return None if refusal is None else replace(refusal, via=VIA_LAST_WRITER)


async def last_writer_reassigned(session: AsyncSession, pattern: RecurringPattern) -> bool:
    """Whether *pattern*'s last writer is an agent other than the author that now works for another person.

    The case :func:`_check_last_writer` refuses with ``on_behalf_of_reassigned``.
    """
    writer_id = pattern.last_written_by_id
    if writer_id is None or writer_id == pattern.author_id:
        return False
    writer = await session.get(User, writer_id, populate_existing=True)
    return writer is not None and writer.is_service_account and writer.works_for_id != pattern.last_writer_person_id


async def _check_agent(
    session: AsyncSession,
    pattern: RecurringPattern,
    project_id: int,
    agent: User,
    principal: acting_principal.ActingPrincipal,
    recorded_person_id: int | None,
) -> Refusal | None:
    """The refusal of agent *agent* (the author or the last writer) for the person recorded at its save, or None.

    ``on_behalf_of_reassigned`` while it works for another person than
    *recorded_person_id* (or for nobody, or for somebody after nobody); else,
    when that is a person, their refusal (:func:`_check_person`). Runs under
    *principal*, the agent's principal for *recorded_person_id*.
    """
    if agent.works_for_id != recorded_person_id:
        return Refusal(REASON_ON_BEHALF_OF_REASSIGNED, agent=(agent, principal))
    if not principal.acts_for_someone_else:
        return None
    return await _check_person(session, pattern, project_id, agent, principal)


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
    a person's, and an agent's reassignment, as ``on_behalf_of_refused`` of
    the agent (the author or the last writer), throttled per pattern, naming
    the pattern as its resource and, in ``details``, the author
    (``author_id``) and which check refused (``via``: ``author`` or
    ``last_writer``).
    """
    if refusal.code == REASON_ISSUE_TRACKING_OFF:
        logger.info(
            "Recurring pattern %d: issue tracking is off in project %d; skipped %d occurrence(s)",
            pattern.id,
            project.id,
            skipped,
        )
        return
    if refusal.agent is None and refusal.code in _AUTHOR_REFUSALS:
        await _report_author_refusal(session, pattern, project, author, refusal, skipped)
        return
    if refusal.agent is None:  # a person's refusal comes only from ``_check_person``, which names the agent
        raise RuntimeError(f"refusal {refusal.code} without the agent it was made for")
    agent, principal = refusal.agent
    extra: dict[str, int | None] | None = None
    if refusal.code == REASON_ON_BEHALF_OF_REASSIGNED:
        extra = {"works_for": agent.works_for_id}
        logger.warning(
            "Recurring pattern %d: agent %d works for %s, not %s as when it saved it, in project %d; "
            "skipped %d occurrence(s)",
            pattern.id,
            agent.id,
            agent.works_for_id,
            principal.on_behalf_of_id,
            project.id,
            skipped,
        )
    elif refusal.code == REASON_TEMPLATE_STATUS_NOT_ALLOWED:
        logger.warning(
            "Recurring pattern %d: the workflow refused the template status for the person of agent %d "
            "in project %d; skipped %d occurrence(s)",
            pattern.id,
            agent.id,
            project.id,
            skipped,
        )
    else:
        logger.warning(
            "Recurring pattern %d: the person agent %d works for lacks %s in project %d (%s); skipped %d occurrence(s)",
            pattern.id,
            agent.id,
            refusal.permission.value,
            project.id,
            refusal.code,
            skipped,
        )
    await acting_principal.audit_refusal(
        session,
        agent,
        principal,
        refusal.audited_permission,
        project.id,
        refusal.code,
        extra=extra,
        resource=("recurring_pattern", pattern.id),
        details={"author_id": author.id, "via": refusal.via},
    )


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
