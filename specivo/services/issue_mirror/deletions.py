"""Text deleted on the forge while a delivery that holds it still waits: it goes at once, and does not come back.

A deletion is more than the change it makes to a link. Whatever becomes of
its delivery (done, waiting for an hourly limit, failed, dropped),

- the waiting deliveries about the same issue or comment lose their text
  first, committed with the start of the try (:func:`purge_waiting`);
- while the deletion waits, and after it was given up, its row still names
  the issue or comment (``repository_delivery_retry.what_is_left``), and
  nothing is created for one it names (:func:`is_told`).

Both only concern deliveries of one integration: a delivery says nothing
reliable about another's repository (:mod:`.work`).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, Exists, exists, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    ISSUE_COMMENT_EVENT,
    ISSUES_EVENT,
    MIRROR_EVENTS,
    RepositoryDelivery,
)
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror.intake import ACTION_DELETED

_ISSUE_ID = RepositoryDelivery.payload["issue"]["id"].astext
_COMMENT_ID = RepositoryDelivery.payload["comment"]["id"].astext
#: Spelled as in the partial index ``ix_repository_deliveries_deletions``, or it is not used.
_IS_DELETION: ColumnElement[bool] = literal_column("repository_deliveries.payload ->> 'action' = 'deleted'")


def _id_of(payload: dict[str, Any], key: str) -> str | None:
    item = payload.get(key)
    found = item.get("id") if isinstance(item, dict) else None
    return None if found is None else str(found)


async def purge_waiting(session: AsyncSession, delivery: RepositoryDelivery) -> None:
    """End what waits about the issue or comment the deletion *delivery* names, without its text; no commit.

    Nothing for a delivery that is not a deletion. A row a worker holds is
    left to it: it finds the deletion.
    """
    payload = delivery.payload or {}
    if delivery.event not in MIRROR_EVENTS or payload.get("action") != ACTION_DELETED:
        return
    on_comment = delivery.event == ISSUE_COMMENT_EVENT
    external_id = _id_of(payload, "comment" if on_comment else "issue")
    if external_id is None:
        return
    waiting = (
        select(RepositoryDelivery.id)
        .where(
            RepositoryDelivery.integration_id == delivery.integration_id,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.event.in_((ISSUE_COMMENT_EVENT,) if on_comment else MIRROR_EVENTS),
            (_COMMENT_ID if on_comment else _ISSUE_ID) == external_id,
            RepositoryDelivery.payload["action"].astext != ACTION_DELETED,
        )
        .with_for_update(skip_locked=True)
    )
    ids = (await session.scalars(waiting)).all()
    if ids:
        what = "comment" if on_comment else "issue"
        await retry.drop_waiting(
            session,
            delivery.integration_id,
            f"The {what} was deleted on the forge before this was mirrored.",
            retry.REASON_DELETED_FIRST,
            only=RepositoryDelivery.id.in_(ids),
        )


def is_told(integration_id: int, issue_id: str, comment_id: str | None = None) -> Exists:
    """SQL: a deletion of the issue (or of its comment *comment_id*) waits or was given up."""
    event = ISSUES_EVENT if comment_id is None else ISSUE_COMMENT_EVENT
    found = exists().where(
        RepositoryDelivery.integration_id == integration_id,
        _IS_DELETION,
        _ISSUE_ID == issue_id,
        RepositoryDelivery.event == event,
    )
    return found if comment_id is None else found.where(_COMMENT_ID == comment_id)
