"""Who may be named in a mirror block: the saver's view of people, and who can see the mirrored issues.

Three checks, each with one place:

- :func:`check_named_people` (every save, the block on or off): each id in
  ``notify_user_ids`` and ``assignee_id``, and each person a rule assigns, is an active person the saver may
  list (``visible_users_clause``), so a save never confirms that an account
  exists to someone who cannot see it.
- :func:`check_rules` (an enabled block): what each rule sets exists and can
  be used by the mirror.
- :func:`notify_list_refusal` (an enabled block): each person to notify can
  see the issues the mirror would create. A sample issue is built the way
  the mirror creates one (author ``$git``, the default assignee, the
  privacy of ``effective_private``) and ``IssueService.users_who_can_view``
  decides, so the assignee counts as an owner of a private issue and holders
  of ``view_private_issues`` pass, by the same rules as every notification.

A rule that was in the block before is not checked again
(:func:`rules_to_check`): a tag deleted since, which deliveries cope with,
must not stand in the way of every other setting.

A refusal is a ``ValidationError`` on ``settings.issue_mirror.<field>`` with
``details = {"reason": ..., "user_id": ...}``, for the first failing index only.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.repository import IssueMirrorRule, IssueMirrorSettings
from specivo.services.issue_mirror import mapping, targets

_FIELD = "settings.issue_mirror"

#: ``details.reason`` of a refused person to notify.
REASON_NOT_A_PERSON = "not_a_person"
REASON_CANNOT_SEE_ISSUES = "cannot_see_issues"
REASON_CANNOT_SEE_PRIVATE = "cannot_see_private_issues"
#: ``details.reason`` of an id the saver may not name: no such active person, or one they cannot see.
REASON_UNKNOWN_PERSON = "unknown_person"


def _refusal(field: str, reason: str, user_id: int) -> ValidationError:
    messages = {
        REASON_NOT_A_PERSON: _("This is a service account, not a person: it cannot be told about mirrored issues."),
        REASON_CANNOT_SEE_ISSUES: _("This person cannot see the issues of this project."),
        REASON_CANNOT_SEE_PRIVATE: _(
            "Mirrored issues will be private, and this person cannot see other people's private issues."
        ),
        REASON_UNKNOWN_PERSON: _("There is no active person with this id that you can see."),
    }
    return ValidationError(messages[reason], field=f"{_FIELD}.{field}", details={"reason": reason, "user_id": user_id})


def rules_to_check(block: IssueMirrorSettings, before: IssueMirrorSettings | None) -> dict[int, IssueMirrorRule]:
    """The rules of *block*, by their place in it, that were not in the block *before*."""
    known = before.rules if before is not None else []
    return {index: rule for index, rule in enumerate(block.rules) if rule not in known}


async def check_named_people(
    session: AsyncSession, block: IssueMirrorSettings, saver: User, *, before: IssueMirrorSettings | None = None
) -> None:
    """Every id of the block is an active person *saver* may list; else the first one's ``ValidationError``.

    *before* is the stored block; its rules are not looked at again.
    """
    from specivo.services.anonymous_user_service import real_users_clause
    from specivo.services.user_listing import visible_users_clause

    named = [(f"notify_user_ids.{index}", user_id) for index, user_id in enumerate(block.notify_user_ids)]
    if block.assignee_id is not None:
        named.append(("assignee_id", block.assignee_id))
    named.extend(
        (f"rules.{index}.target_id", rule.target_id)
        for index, rule in rules_to_check(block, before).items()
        if rule.target == mapping.ASSIGNEE
    )
    if not named:
        return
    stmt = select(User.id).where(
        User.id.in_([user_id for _field, user_id in named]), User.status == "active", real_users_clause()
    )
    visible = await visible_users_clause(session, saver)
    if visible is not None:
        stmt = stmt.where(visible)
    known = set(await session.scalars(stmt))
    for field, user_id in named:
        if user_id not in known:
            raise _refusal(field, REASON_UNKNOWN_PERSON, user_id)


async def check_rules(
    session: AsyncSession,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
    *,
    before: IssueMirrorSettings | None,
) -> None:
    """What the rules not in *before* set can be used in *project* (:func:`.targets.refusals`); else the first error."""
    refused = await targets.refusals(session, project, rules_to_check(block, before), git)
    if not refused:
        return
    index = min(refused)
    messages = {
        targets.REASON_UNKNOWN_TARGET: _("What this rule sets does not exist here."),
        targets.REASON_NO_DEFAULT_STATUS: _("Give this tracker a default status first: mirrored issues start in it."),
        targets.REASON_TRACKER_REQUIRES_METADATA: _(
            "This tracker requires metadata in this project, which mirrored issues cannot fill. Choose another."
        ),
        targets.REASON_NOT_ASSIGNABLE: _("This user cannot be assigned issues in this project."),
    }
    raise ValidationError(
        messages[refused[index]],
        field=f"{_FIELD}.rules.{index}.target_id",
        details={"reason": refused[index], "target_id": block.rules[index].target_id},
    )


async def notify_list_refusal(
    session: AsyncSession,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
    *,
    private: bool,
) -> ValidationError | None:
    """The refusal of the first person to notify who cannot see the mirrored issues, or None.

    *private*: the issues will be private (chosen or forced).
    """
    ids = list(block.notify_user_ids)
    if not ids:
        return None
    service_accounts = await _service_account_ids(session, ids)
    see_issues = await _viewers(session, project, block, git, ids, is_private=False)
    see_private = await _viewers(session, project, block, git, ids, is_private=True) if private else see_issues
    for index, user_id in enumerate(ids):
        if user_id in service_accounts:
            reason = REASON_NOT_A_PERSON
        elif user_id not in see_issues:
            reason = REASON_CANNOT_SEE_ISSUES
        elif user_id not in see_private:
            reason = REASON_CANNOT_SEE_PRIVATE
        else:
            continue
        return _refusal(f"notify_user_ids.{index}", reason, user_id)
    return None


async def _viewers(
    session: AsyncSession,
    project: Project,
    block: IssueMirrorSettings,
    git: User,
    ids: Sequence[int],
    *,
    is_private: bool,
) -> set[int]:
    """Who among *ids* could see an issue the mirror creates, never added to the session."""
    from specivo.services.issue_service import IssueService

    sample = Issue(
        project_id=project.id,
        is_private=is_private,
        author_id=git.id,
        assigned_to_id=block.assignee_id,
        on_behalf_of_id=None,
    )
    return {user.id for user in await IssueService().users_who_can_view(session, sample, ids)}


async def _service_account_ids(session: AsyncSession, ids: Sequence[int]) -> set[int]:
    rows = await session.scalars(select(User.id).where(User.id.in_(ids), User.is_service_account.is_(True)))
    return set(rows)
