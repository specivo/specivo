"""Text deleted on the forge while a delivery that holds it still waits: it goes at once, and does not come back.

A deletion is more than the change it makes to a link. Whatever becomes of
its delivery (done, waiting for an hourly limit, failed, dropped),

- the waiting deliveries about the same issue or comment end without their text
  first, committed with the start of the try (:func:`purge_waiting`). A transfer
  only loses its text: a link still has to follow it;
- the copy of a comment loses its text, also when the integration was disabled
  or mirroring turned off before the deletion was processed. Then nothing else
  is written (``comments``);
- one that arrives later and would wait ends too (:func:`ends_instead_of_waiting`);
- while the deletion waits, and after it was given up, its row still names
  the issue or comment (``repository_delivery_retry.what_is_left``), and
  nothing is created for one it names (:func:`is_told`). The commit that takes
  the ids away also writes the mark, so whoever reads both in two statements
  asks for the deletion first, or holds the link's lock, as comments do.

Both only concern deliveries of one integration: a delivery says nothing
reliable about another's repository (:mod:`.work`).

What is remembered once a deletion is done has one writer and one reader each:
the mark of an issue without a link (:func:`.work.mark`, :func:`.work.mark_of`)
and the row of a comment without text (``comments._delete``, ``comments._resolve``).
Nothing here reads them.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Exists,
    Text,
    cast,
    exists,
    literal,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.lock_timeout import local_lock_timeout
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    ISSUE_COMMENT_EVENT,
    ISSUES_EVENT,
    MIRROR_EVENTS,
    RepositoryDelivery,
)
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror.intake import ACTION_DELETED, ACTION_TRANSFERRED

#: How long a deletion waits for the rows other workers hold; the sweeper tries it again.
_LOCK_TIMEOUT = "10s"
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


def only_removes(delivery: RepositoryDelivery) -> bool:
    """Whether the delivery tells of a deleted comment: its copy goes also when nothing is mirrored any more."""
    return delivery.event == ISSUE_COMMENT_EVENT and (delivery.payload or {}).get("action") == ACTION_DELETED


async def purge_waiting(session: AsyncSession, delivery: RepositoryDelivery) -> None:
    """End what waits about the issue or comment the deletion *delivery* names, without its text; no commit.

    Nothing for a delivery that is not a deletion. Waits for a row that a
    worker holds: it is done then, or waits on and ends here. That worker never
    waits for the row of a deletion, so the two cannot wait for each other. A
    change of the repository's address can, as it ends all rows; the database
    then ends one of the two. The sweeper brings a deletion back.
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
        .order_by(RepositoryDelivery.id)
        .with_for_update()
    )
    async with local_lock_timeout(session, _LOCK_TIMEOUT):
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


def is_no_deletion() -> ColumnElement[bool]:
    """SQL: the delivery does not tell of a deletion."""
    other: ColumnElement[bool] = RepositoryDelivery.payload["action"].astext.is_distinct_from(ACTION_DELETED)
    return other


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


async def ends_instead_of_waiting(session: AsyncSession, delivery_pk: int) -> bool:
    """Whether the row, about to wait, is about something :func:`is_told` holds for. No commit.

    Not a deletion itself, and not a transfer: that one waits on without its text.
    """
    row = (
        await session.execute(
            select(RepositoryDelivery.payload, RepositoryDelivery.integration_id).where(
                RepositoryDelivery.id == delivery_pk
            )
        )
    ).one_or_none()
    payload = row.payload if row is not None else None
    if row is None or payload is None or payload.get("action") == ACTION_DELETED:
        return False
    issue_id, comment_id = _id_of(payload, "issue"), _id_of(payload, "comment")
    if issue_id is None:
        return False
    told = [is_told(row.integration_id, issue_id)]
    if comment_id is not None:
        told.append(is_told(row.integration_id, issue_id, comment_id))
    if not await session.scalar(select(or_(*told))):
        return False
    if payload.get("action") == ACTION_TRANSFERRED:
        await _strip_text(session, [delivery_pk])
        return False
    return True


async def forget_given_up(session: AsyncSession, integration_id: int) -> None:
    """The integration has another address now: what its deletions named is no longer about it. No commit."""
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
