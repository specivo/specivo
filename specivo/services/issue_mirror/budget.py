"""The hourly budgets of the issue mirror, and what happens to a delivery that has to wait.

A repository may mirror so many new issues and so many new comments an hour,
each counted apart in Valkey (``rl:<prefix>:<integration id>``). A delivery
over the budget waits for its turn in the coming windows
(:func:`wait_or_drop`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import ColumnElement, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import ISSUE_MIRROR_BACKLOG_MAX, ISSUE_MIRROR_UNKNOWN_ISSUE_MAX
from specivo.core.rate_limit import RateLimiter
from specivo.core.utils import utcnow
from specivo.models.repository import DELIVERY_ACCEPTED, DELIVERY_IGNORED, ISSUE_COMMENT_EVENT, RepositoryDelivery
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror.intake import ACTION_CREATED, ACTION_DELETED, ACTION_OPENED

logger = logging.getLogger(__name__)

#: A comment waits for an issue that no delivery has told about yet.
REASON_WAITS_FOR_ISSUE = "waits_for_issue"
REASON_DELETED_FIRST = "deleted_first"
_HOUR = 3600
#: SQL: a delivery row holds a new issue or comment (not a change to one).
_IS_NEW: ColumnElement[bool] = RepositoryDelivery.payload["action"].astext.in_((ACTION_OPENED, ACTION_CREATED))
#: SQL: a delivery row holds the deletion of a comment.
_IS_DELETED_COMMENT: ColumnElement[bool] = and_(
    RepositoryDelivery.event == ISSUE_COMMENT_EVENT, RepositoryDelivery.payload["action"].astext == ACTION_DELETED
)
_COMMENT_ID = RepositoryDelivery.payload["comment"]["id"].astext


@dataclass(frozen=True, slots=True)
class Budget:
    """What one repository may mirror an hour; *setting* names the limit in the settings."""

    prefix: str
    setting: str
    what: str

    @property
    def per_hour(self) -> int:
        return int(getattr(get_settings(), self.setting))

    def limiter(self) -> RateLimiter:
        return RateLimiter(self.prefix, self.per_hour, _HOUR)


ISSUES = Budget("issue_mirror", "issue_mirror_issues_per_hour", "issues")
COMMENTS = Budget("issue_mirror_comments", "issue_mirror_comments_per_hour", "comments")


def budget_of(event: str) -> Budget:
    """The budget the deliveries of the forge event *event* spend."""
    return COMMENTS if event == ISSUE_COMMENT_EVENT else ISSUES


async def spend(budget: Budget, integration_id: int) -> str | None:
    """Spend one of the integration's *budget* this hour; else ``DeliveryDeferred`` until the window opens.

    Returns the window entry written (None when nothing was: limits off, or
    Valkey unreachable, which lets the work through as every limit does).
    """
    if not get_settings().rate_limit_enabled:
        return None
    allowed, _remaining, retry_after, entry = await budget.limiter().acquire(str(integration_id))
    if not allowed:
        wait = max(int(retry_after), 1)
        logger.info(
            "Repository %d mirrored its hourly limit of %s; the next waits %ds", integration_id, budget.what, wait
        )
        raise retry.DeliveryDeferred(
            utcnow() + timedelta(seconds=wait),
            f"The hourly limit of {budget.per_hour} mirrored {budget.what} is reached; "
            f"this one waits about {wait // 60 + 1} min.",
        )
    return entry


async def release(budget: Budget, integration_id: int, entry: str | None) -> None:
    """Take back an *entry* of :func:`spend` whose work was undone."""
    if entry is not None:
        await budget.limiter().release(str(integration_id), entry)


async def _same_kind(session: AsyncSession, delivery_pk: int) -> ColumnElement[bool]:
    """SQL: rows that wait in the same line as row *delivery_pk*: new issues (or comments), changes, deleted comments.

    Lines of their own, so an outsider who edits one waiting issue over and
    over neither delays the new issues behind it nor fills their backlog.
    """
    if await _is_deleted_comment(session, delivery_pk):
        return _IS_DELETED_COMMENT
    is_new = await session.scalar(select(_IS_NEW).where(RepositoryDelivery.id == delivery_pk))
    return _IS_NEW if is_new else and_(_IS_NEW.is_not(True), _IS_DELETED_COMMENT.is_not(True))


async def _is_deleted_comment(session: AsyncSession, delivery_pk: int) -> bool:
    return bool(await session.scalar(select(_IS_DELETED_COMMENT).where(RepositoryDelivery.id == delivery_pk)))


async def _backlog_full(
    session: AsyncSession, delivery_pk: int, integration_id: int, event: str, reason: str, line: ColumnElement[bool]
) -> bool:
    """Whether the most other *event* deliveries of the integration that may wait in *line* do.

    Comments on unknown issues are looked at again and again, so far fewer of them may wait.
    """
    most = ISSUE_MIRROR_BACKLOG_MAX
    if reason == REASON_WAITS_FOR_ISSUE:
        most = min(most, ISSUE_MIRROR_UNKNOWN_ISSUE_MAX)
        line = and_(line, or_(RepositoryDelivery.reason == reason, RepositoryDelivery.id == delivery_pk))
    waiting = await retry.waiting_count(session, integration_id, event, cap=most + 1, line=line)
    # The row being deferred is still accepted and counted.
    return waiting - 1 >= most


async def _drop_text_of_deleted(session: AsyncSession, delivery_pk: int, integration_id: int) -> None:
    """Before a deletion is dropped: the waiting text of its comment goes, or it would be copied later. No commit."""
    comment_id = await session.scalar(select(_COMMENT_ID).where(RepositoryDelivery.id == delivery_pk))
    await session.execute(
        update(RepositoryDelivery)
        .where(
            RepositoryDelivery.integration_id == integration_id,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.event == ISSUE_COMMENT_EVENT,
            RepositoryDelivery.id != delivery_pk,
            _COMMENT_ID == comment_id,
        )
        .values(
            status=DELIVERY_IGNORED,
            detail="The comment was deleted before it was copied.",
            reason=REASON_DELETED_FIRST,
            payload=None,
            processed_at=utcnow(),
            next_attempt_at=None,
        )
        .execution_options(synchronize_session=False)
    )


async def wait_or_drop(
    session: AsyncSession, delivery_pk: int, integration_id: int, event: str, wait: retry.DeliveryDeferred
) -> retry.Outcome:
    """A deferred row waits for its turn; past the backlog limit it is dropped without its payload.

    Rows waiting for the hourly window do not all wake when it opens: a row
    with *n* rows of the integration ahead of it waits ``n // per_hour``
    more hours, so each window wakes about as many as it can take. New ones
    and changes, issues and comments are counted apart (:func:`_same_kind`).
    A dropped deletion of a comment takes the comment's waiting text with it.
    """
    budget = budget_of(event)
    line = await _same_kind(session, delivery_pk)
    if await _backlog_full(session, delivery_pk, integration_id, event, wait.reason, line):
        if line is _IS_DELETED_COMMENT:
            await _drop_text_of_deleted(session, delivery_pk, integration_id)
        return await retry.drop(
            session,
            delivery_pk,
            f"Too many {budget.what} wait already; this one was dropped. Redeliver it on the forge later.",
            retry.REASON_BACKLOG_FULL,
        )
    if wait.reason == retry.REASON_HOURLY_LIMIT:
        ahead = await retry.waiting_ahead(
            session, integration_id, event, delivery_pk, cap=ISSUE_MIRROR_BACKLOG_MAX, line=line
        )
        wait = retry.DeliveryDeferred(
            wait.until + timedelta(seconds=(ahead // max(budget.per_hour, 1)) * _HOUR), wait.detail, reason=wait.reason
        )
    return await retry.defer(session, delivery_pk, wait)
