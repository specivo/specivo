"""The "on behalf of" guard of AI usage writes: an agent never logs or changes usage its person could not.

Part of :mod:`specivo.services.agent_write_guard` (its rules and its refusal
apply here unchanged), kept apart for size. ``AiUsageService`` calls
:func:`ai_usage_edit` for an edit, an exclusion, an inclusion or a deletion
(``update``, ``set_excluded``, ``delete``), :func:`ai_usage_move` for a move
within a project, and :func:`ai_usage_log` at the end of ``require_can_log``
for new usage, a reporter's replay and re-attribution, and a move to another
project. :func:`ai_usage_person_target`, :func:`ai_usage_person_logs_for_others`
and :func:`ai_usage_log_for_others` keep the "log for others" gate against
login enumeration in step with the person's rights. :func:`ai_usage_sees_account`
is the view of billing accounts a billing override checks.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from specivo.core.exceptions import NotFoundError
from specivo.services import acting_principal, agent_write_guard
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.ai_billing_account import AiBillingAccount
    from specivo.models.ai_usage_entry import AiUsageEntry
    from specivo.models.user import User


async def ai_usage_edit(session: AsyncSession, actor: User, entry: AiUsageEntry) -> None:
    """An edit, an exclusion, an inclusion or a deletion of AI usage *entry*: the person must be able to make it.

    The person's own entries and the agent's own need the person's right to
    report usage (``log_ai_usage``, or ``manage_ai_usage``), anybody else's
    (the person's other agents' included) ``manage_ai_usage``; an
    administrator person passes. The person must see the entry's issue, and
    read the entry as the REST route lets them (``AiUsageService.get_visible``),
    except the agent's own entries, which the person reads through the issue
    only (an ``own`` AI usage visibility never shows another account's
    entries). Any entry in the agent's name counts as its own, also one
    logged while it worked for somebody else. An unassigned entry (no
    project) is the person's own or the agent's, or else needs an
    administrator person, as for the actor (``AiUsageService.can_edit``).

    Deliberately stricter than ``can_edit`` for the person's own entries,
    which a person may change without any permission and whatever the issue:
    an agent needs the person's ``log_ai_usage`` there and the issue seen.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    agents_own = entry.user_id == actor.id
    owns = agents_own or entry.user_id == principal.on_behalf_of_id
    if entry.project_id is None:
        await _unassigned_ai_usage_edit(session, actor, entry, agents_own=agents_own, owns=owns)
        return
    permission = Permission.MANAGE_AI_USAGE
    if owns and await acting_principal.person_refusal(session, actor, permission, entry.project_id) is not None:
        permission = Permission.LOG_AI_USAGE
    await agent_write_guard.require_in_project(session, actor, permission, entry.project_id, issue_ids=[entry.issue_id])
    if not agents_own and not await _person_reads_ai_usage(session, principal.on_behalf_of_id, entry.id):
        await acting_principal.refuse(
            session, actor, principal, permission, entry.project_id, acting_principal.CODE_NOT_PERMITTED
        )


def ai_usage_sees_account(actor: User, account: AiBillingAccount) -> bool:
    """Whether *actor* may pick *account* for a billing override (``AiUsageService.update``).

    The person's view for an agent working for a person, the actor's
    otherwise (``AiBillingAccountService.can_view``). Instance accounts are
    everyone's; a personal account is its owner's and the administrators'.
    Service accounts own none, and an administrator agent holds admin rights
    only while its person is an administrator (``is_global_admin``), so the
    one account the agent adds to its own view is the person's own: the
    agent sets it on the person's entries as the person could.
    """
    from specivo.services.ai_billing_account_service import AiBillingAccountService

    if AiBillingAccountService.can_view(actor, account):
        return True
    person_id = acting_principal.person_acted_for(actor.id)
    return person_id is not None and account.owner_user_id == person_id


async def ai_usage_log(
    session: AsyncSession,
    actor: User,
    target: User,
    project_id: int | None,
    issue_id: int | None,
    *,
    audit: bool = True,
) -> None:
    """New AI usage in *target*'s name in *project_id* (None: unassigned), on *issue_id* when given.

    Run at the end of ``AiUsageService.require_can_log``, after the actor's
    own rule, so every path that logs usage gets it: REST create (a
    project's route and ``/my/ai-usage/``), ``specivo_log_ai_usage``,
    ``create_for``, the reporter ingest (``upsert`` and ``_replace``: a new
    bucket, a replay of a stored one and a re-attribution), the agent
    activity ingest, and a move of an entry to another project or out of
    any (``ai_usage_move`` leaves those to this check).

    The person's own usage and the agent's own need the person's
    ``log_ai_usage`` there, anybody else's (the person's other agents'
    included) ``log_ai_usage_for_others``, and the person must see the
    issue. Unassigned usage of the person or the agent needs nothing, anybody
    else's needs an administrator person (``is_global_admin``).

    *audit* False is for a probe that drops what it may not use (an inferred
    attribution hint, an agent session's issue): the refusal is raised but
    not audited, since nobody asked for that write.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    owns = target.id in (actor.id, principal.on_behalf_of_id)
    await _ai_usage_log_checked(session, actor, principal, owns, project_id, issue_id, audit=audit)


async def ai_usage_log_for_others(session: AsyncSession, actor: User, project_id: int | None) -> None:
    """:func:`ai_usage_log` for a login not yet looked up (``AiUsageService.resolve_target``).

    Refuses (audited) an agent whose person may not log anybody else's usage
    in *project_id* (None: unassigned), before the login is looked up, so the
    answer is the same for every login. The person's own login is resolved
    before this (:func:`ai_usage_person_target`).
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    await _ai_usage_log_checked(session, actor, principal, False, project_id, None, audit=True)


async def _ai_usage_log_checked(
    session: AsyncSession,
    actor: User,
    principal: acting_principal.ActingPrincipal,
    owns: bool,
    project_id: int | None,
    issue_id: int | None,
    *,
    audit: bool,
) -> None:
    permission = Permission.LOG_AI_USAGE if owns else Permission.LOG_AI_USAGE_FOR_OTHERS
    code = await _ai_usage_log_refusal(session, actor, principal, permission, owns, project_id, issue_id)
    if code is None:
        return
    if audit:
        await acting_principal.refuse(session, actor, principal, permission, project_id, code)
    raise acting_principal.refusal_error(code)


async def _ai_usage_log_refusal(
    session: AsyncSession,
    actor: User,
    principal: acting_principal.ActingPrincipal,
    permission: Permission,
    owns: bool,
    project_id: int | None,
    issue_id: int | None,
) -> str | None:
    """Why :func:`ai_usage_log` refuses the person: a refusal code, or None."""
    if project_id is not None:
        items: list[acting_principal.Item] = [("issue", issue_id)] if issue_id is not None else []
        return await acting_principal.person_refusal(session, actor, permission, project_id, items)
    from specivo.models.user import User as UserModel
    from specivo.services.api_key_scope import is_global_admin

    # Read afresh, as person_refusal does: a long ingest batch sees a deactivation at once.
    person = await session.get(UserModel, principal.on_behalf_of_id, populate_existing=True)
    if person is None or person.status != "active" or person.is_system_principal:
        return acting_principal.CODE_INACTIVE
    return None if owns or is_global_admin(person) else acting_principal.CODE_NOT_PERMITTED


async def ai_usage_person_target(session: AsyncSession, actor: User, login: str) -> User | None:
    """The person *actor* works for when *login* names them, else None.

    Logging in that person's name needs only their ``log_ai_usage``
    (:func:`ai_usage_log`), so the "log for others" gate against login
    enumeration does not apply to the one login the agent already knows.
    """
    person_id = acting_principal.person_acted_for(actor.id)
    if person_id is None:
        return None
    from specivo.models.user import User as UserModel

    person = await session.get(UserModel, person_id)
    return person if person is not None and person.login.lower() == login.strip().lower() else None


async def ai_usage_person_logs_for_others(session: AsyncSession, actor: User, project_ids: Iterable[int]) -> bool:
    """Whether *actor*'s person may log others' usage in one of *project_ids*; True unless *actor* acts for one.

    The person's half of ``AiUsageService.may_log_for_others`` (and
    ``_anywhere``): an agent tells logins apart only where its person could.
    Unassigned usage needs no extra check: an administrator agent keeps its
    rights only while its person is an administrator. Audits nothing.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return True
    for project_id in project_ids:
        refusal = await acting_principal.person_refusal(session, actor, Permission.LOG_AI_USAGE_FOR_OTHERS, project_id)
        if refusal is None:
            return True
    return False


async def ai_usage_move(
    session: AsyncSession, actor: User, entry: AiUsageEntry, project_id: int | None, issue_id: int | None
) -> None:
    """A move of AI usage *entry* to *project_id* and *issue_id* within its project: the person sees the new issue.

    Called after :func:`ai_usage_edit` (which checked the entry where it is)
    and after the actor's own move check. A move to another project, or out
    of any, is checked like logging the entry there in its user's name: the
    actor's check (``AiUsageService.require_can_log``) runs
    :func:`ai_usage_log`, so nothing is left to do here for it.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    if project_id is not None and project_id == entry.project_id:
        await agent_write_guard.require_person_rule(
            session, actor, Permission.VIEW_ISSUES, project_id, _anyone, issue_ids=[issue_id]
        )


async def _anyone(_person: User) -> bool:
    """A :data:`PersonRule` every active person passes (only the issues of the write are checked)."""
    return True


async def _unassigned_ai_usage_edit(
    session: AsyncSession, actor: User, entry: AiUsageEntry, *, agents_own: bool, owns: bool
) -> None:
    """:func:`ai_usage_edit` for an entry without a project: anybody else's needs an administrator person."""
    from specivo.services.api_key_scope import is_global_admin

    async def rule(person: User) -> bool:
        if agents_own:
            return True
        if not owns and not is_global_admin(person):
            return False
        return await _person_reads_ai_usage(session, person.id, entry.id)

    permission = Permission.LOG_AI_USAGE if owns else Permission.MANAGE_AI_USAGE
    await agent_write_guard.require_person_rule(session, actor, permission, None, rule)


async def _person_reads_ai_usage(session: AsyncSession, person_id: int | None, entry_id: int) -> bool:
    """Whether the person *person_id* may open AI usage entry *entry_id* (``AiUsageService.get_visible``)."""
    from specivo.models.user import User as UserModel
    from specivo.services.ai_usage_service import AiUsageService

    person = await session.get(UserModel, person_id) if person_id is not None else None
    if person is None:  # pragma: no cover - the permission check refused a missing person already
        return False
    try:
        await AiUsageService().get_visible(session, entry_id, person)
    except NotFoundError:
        return False
    return True
