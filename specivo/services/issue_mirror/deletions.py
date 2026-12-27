"""Text deleted on the forge while a delivery that holds it still waits: it goes at once, and does not come back.

A deletion is more than the change it makes to a link. Whatever becomes of
its delivery (done, waiting for an hourly limit, failed, dropped),

- the waiting deliveries about the same issue or comment end without their text
  first, committed with the start of the try (:func:`purge_waiting`). A transfer
  only loses its text: a link still has to follow it;
- one that a worker held just then ends when it would wait on (:func:`is_gone`);
- while the deletion waits, and after it was given up, its row still names
  the issue or comment (``repository_delivery_retry.what_is_left``), and
  nothing is created for one it names (:func:`is_told`).

Both only concern deliveries of one integration: a delivery says nothing
reliable about another's repository (:mod:`.work`).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ARRAY, ColumnElement, Exists, Text, cast, exists, literal, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue_mirror import MirroredComment, MirroredIssue
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    ISSUE_COMMENT_EVENT,
    ISSUES_EVENT,
    MIRROR_EVENTS,
    RepositoryDelivery,
    RepositoryIntegration,
)
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror.intake import ACTION_DELETED, ACTION_TRANSFERRED

_ISSUE_ID = RepositoryDelivery.payload["issue"]["id"].astext
_COMMENT_ID = RepositoryDelivery.payload["comment"]["id"].astext
#: These two are spelled as in the partial index ``ix_repository_deliveries_deletions``, or it is not used.
_ISSUE_ID_INDEXED: ColumnElement[str] = literal_column("(repository_deliveries.payload -> 'issue' ->> 'id')", Text)
_IS_DELETION: ColumnElement[bool] = literal_column("repository_deliveries.payload ->> 'action' = 'deleted'")


#: The text of an issue in the payload of its transfer.
_TEXT_PATHS = ("{issue,title}", "{issue,body}", "{changes,new_issue,title}", "{changes,new_issue,body}")


def _id_of(payload: dict[str, Any], key: str) -> str | None:
    item = payload.get(key)
    found = item.get("id") if isinstance(item, dict) else None
    return None if found is None else str(found)


async def purge_waiting(session: AsyncSession, delivery: RepositoryDelivery) -> None:
    """End what waits about the issue or comment the deletion *delivery* names, without its text; no commit.

    Nothing for a delivery that is not a deletion. A row a worker holds is
    left to it: it finds the deletion (:func:`is_told`, :func:`is_gone`).
    """
    payload = delivery.payload or {}
    if delivery.event not in MIRROR_EVENTS or payload.get("action") != ACTION_DELETED:
        return
    on_comment = delivery.event == ISSUE_COMMENT_EVENT
    external_id = _id_of(payload, "comment" if on_comment else "issue")
    if external_id is None:
        return
    waiting = (
        select(RepositoryDelivery.id, RepositoryDelivery.payload["action"].astext)
        .where(
            RepositoryDelivery.integration_id == delivery.integration_id,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.event.in_((ISSUE_COMMENT_EVENT,) if on_comment else MIRROR_EVENTS),
            (_COMMENT_ID if on_comment else _ISSUE_ID) == external_id,
            RepositoryDelivery.payload["action"].astext != ACTION_DELETED,
        )
        .with_for_update(skip_locked=True)
    )
    rows = (await session.execute(waiting)).all()
    transfers = [row_id for row_id, action in rows if action == ACTION_TRANSFERRED]
    ids = [row_id for row_id, action in rows if action != ACTION_TRANSFERRED]
    if transfers:
        await _strip_text(session, transfers)
    if ids:
        what = "comment" if on_comment else "issue"
        await retry.drop_waiting(
            session,
            delivery.integration_id,
            f"The {what} was deleted on the forge before this was mirrored.",
            retry.REASON_DELETED_FIRST,
            only=RepositoryDelivery.id.in_(ids),
        )


async def _strip_text(session: AsyncSession, ids: list[int]) -> None:
    payload: Any = RepositoryDelivery.payload
    for path in _TEXT_PATHS:
        payload = payload.op("#-", return_type=JSONB())(cast(literal(path, Text), ARRAY(Text)))
    await session.execute(
        update(RepositoryDelivery)
        .where(RepositoryDelivery.id.in_(ids))
        .values(payload=payload)
        .execution_options(synchronize_session=False)
    )


def is_told(integration_id: int, issue_id: str, comment_id: str | None = None) -> Exists:
    """SQL: a deletion of the issue (or of its comment *comment_id*) waits or was given up."""
    event = ISSUES_EVENT if comment_id is None else ISSUE_COMMENT_EVENT
    found = exists().where(
        RepositoryDelivery.integration_id == integration_id,
        _IS_DELETION,
        _ISSUE_ID_INDEXED == issue_id,
        RepositoryDelivery.event == event,
    )
    return found if comment_id is None else found.where(_COMMENT_ID == comment_id)


async def is_gone(session: AsyncSession, delivery_pk: int) -> bool:
    """Whether the issue or comment a waiting row is about was deleted, whatever became of that deletion.

    False for a deletion, which has its own work, and for a transfer (:func:`purge_waiting`).
    """
    found = (
        await session.execute(
            select(RepositoryDelivery.payload, RepositoryIntegration.id, RepositoryIntegration.project_id)
            .join(RepositoryIntegration, RepositoryIntegration.id == RepositoryDelivery.integration_id)
            .where(RepositoryDelivery.id == delivery_pk, RepositoryDelivery.event.in_(MIRROR_EVENTS))
        )
    ).one_or_none()
    if found is None or found.payload is None:
        return False
    payload: dict[str, Any] = found.payload
    integration_id, project_id = found.id, found.project_id
    issue_id, comment_id = _id_of(payload, "issue"), _id_of(payload, "comment")
    if issue_id is None or payload.get("action") in (ACTION_DELETED, ACTION_TRANSFERRED):
        return False
    marks = MirroredIssue.applied[mirror_applied.MARKS]
    link = exists().where(MirroredIssue.project_id == project_id, MirroredIssue.external_id == issue_id)
    gone = [is_told(integration_id, issue_id), link.where(marks.op("?")(str(integration_id)))]
    if comment_id is not None:
        gone.append(is_told(integration_id, issue_id, comment_id))
        gone.append(
            link.where(
                MirroredIssue.integration_id == integration_id,
                MirroredComment.mirrored_issue_id == MirroredIssue.id,
                MirroredComment.external_id == comment_id,
                MirroredComment.journal_id.is_(None),
            )
        )
    return bool(await session.scalar(select(or_(*gone))))


async def forget_given_up(session: AsyncSession, integration_id: int) -> None:
    """The integration is another repository's now: what its deletions named is no longer about it. No commit."""
    await session.execute(
        update(RepositoryDelivery)
        .where(
            RepositoryDelivery.integration_id == integration_id,
            RepositoryDelivery.status != DELIVERY_ACCEPTED,
            RepositoryDelivery.event.in_(MIRROR_EVENTS),
            _IS_DELETION,
        )
        .values(payload=None)
        .execution_options(synchronize_session=False)
    )
