"""Which issues are a user's own: the one rule behind the ``own`` issue visibility and the authorship rights.

An issue is *user*'s own when:

* it is assigned to them;
* an agent created it for them (``issues.on_behalf_of_id``, set by
  ``IssueService.create`` when a service account working for a person creates
  an issue, and never changed afterwards);
* they authored it. A person's authorship always counts. A service account's
  (an agent's) counts only while the issue was created for the person the
  agent works for now: ``on_behalf_of_id`` equals the agent's ``works_for_id``.
  For an autonomous agent (``works_for_id`` NULL) that is the issues it created
  for nobody (``on_behalf_of_id`` NULL). So an agent an administrator moves to
  another person stops counting the previous person's issues as its own, and
  an agent working for a person does not count an issue whose person is not
  recorded (NULL: created autonomously, or not filled by the backfill).

The rule has one definition per form, all here: :func:`owns` (a loaded issue),
:func:`own_clause` (SQLAlchemy; :func:`own_clause_on` over other columns, a
recurring pattern's template in ``pattern_visibility``) and :func:`own_sql` with :func:`own_sql_params`
(raw SQL). Its readers: the issue visibility (``IssueService``), search
(``SearchService``), live-update delivery (``specivo.realtime.topics``), and the
authorship rights of thread resolve (``CommentService.can_resolve``) and of
files (``AttachmentService.can_attach_to_container``), which the "on behalf of"
guard runs for an agent's person.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, false, or_

from specivo.models.issue import Issue

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User


def authorship_counts(*, is_agent: bool, works_for_id: int | None, on_behalf_of_id: int | None) -> bool:
    """Whether an issue authored by a user counts as theirs, given the person it was created for.

    *is_agent* and *works_for_id* describe the author (a service account and
    the person it works for now); *on_behalf_of_id* is the issue's.
    """
    return not is_agent or on_behalf_of_id == works_for_id


def created(user: User, *, author_id: int | None, on_behalf_of_id: int | None) -> bool:
    """Whether *user* created an issue with these fields, or an agent created it for them.

    The authorship part of :func:`owns`, without the assignee: what
    ``add_issues`` needs to add files to an issue.
    """
    if user.is_anonymous:
        return False
    if on_behalf_of_id == user.id:
        return True
    return author_id == user.id and authorship_counts(
        is_agent=user.is_service_account, works_for_id=user.works_for_id, on_behalf_of_id=on_behalf_of_id
    )


def owns(user: User, *, author_id: int | None, assigned_to_id: int | None, on_behalf_of_id: int | None) -> bool:
    """Whether an issue with these fields is *user*'s own (never for the anonymous user)."""
    if user.is_anonymous:
        return False
    return assigned_to_id == user.id or created(user, author_id=author_id, on_behalf_of_id=on_behalf_of_id)


def owns_issue(user: User, issue: Issue) -> bool:
    """:func:`owns` for a loaded *issue*."""
    return owns(
        user, author_id=issue.author_id, assigned_to_id=issue.assigned_to_id, on_behalf_of_id=issue.on_behalf_of_id
    )


def own_clause(user: User) -> ColumnElement[bool]:
    """:func:`owns` as a predicate on ``issues``: one extra condition, no extra query."""
    return own_clause_on(
        user, author_id=Issue.author_id, assigned_to_id=Issue.assigned_to_id, on_behalf_of_id=Issue.on_behalf_of_id
    )


def own_clause_on(
    user: User,
    *,
    author_id: ColumnElement[Any] | Any,
    assigned_to_id: ColumnElement[Any] | Any,
    on_behalf_of_id: ColumnElement[Any] | Any,
) -> ColumnElement[bool]:
    """:func:`owns` as a predicate over any row with these three columns (an issue, a recurring pattern's template)."""
    if user.is_anonymous:
        return false()
    authored: ColumnElement[bool] = author_id == user.id
    if user.is_service_account:
        person = on_behalf_of_id.is_(None) if user.works_for_id is None else on_behalf_of_id == user.works_for_id
        authored = and_(authored, person)
    return or_(authored, assigned_to_id == user.id, on_behalf_of_id == user.id)


def own_sql(alias: str) -> str:
    """:func:`owns` as raw SQL on issue row *alias*; binds the parameters of :func:`own_sql_params`."""
    return (
        f"({alias}.assigned_to_id = :current_user_id OR {alias}.on_behalf_of_id = :current_user_id"
        f" OR ({alias}.author_id = :current_user_id"
        f" AND (CAST(:own_any_authorship AS boolean)"
        f" OR {alias}.on_behalf_of_id IS NOT DISTINCT FROM :own_authored_for)))"
    )


def own_sql_params(user: User) -> dict[str, Any]:
    """The parameters :func:`own_sql` reads besides ``current_user_id`` (NULL for the anonymous user)."""
    return {"own_any_authorship": not user.is_service_account, "own_authored_for": user.works_for_id}
