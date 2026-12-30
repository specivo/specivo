"""The status line of issue mirroring per repository, for the Repositories tab and the API.

:func:`mirror_status_for` computes it for every repository of a page in one
statement: the latest mirrored issue its reader may see, the latest failed ``issues`` or
``issue_comment`` delivery (its reason code, never payload text), how many of them wait,
and how many were dropped for a full backlog in the last 30 days.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from sqlalchemy import and_, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    DELIVERY_FAILED,
    DELIVERY_IGNORED,
    MIRROR_EVENTS,
    RepositoryDelivery,
    RepositoryIntegration,
)
from specivo.models.user import User
from specivo.schemas.repository import IssueMirrorFailureOut, IssueMirrorLastIssueOut, IssueMirrorStatusOut
from specivo.services.repository_delivery_retry import REASON_BACKLOG_FULL

#: What :func:`mirror_status_for` returns per integration.
IssueMirrorStatus = IssueMirrorStatusOut

_DROPPED_DAYS = 30
_UNKNOWN_REASON = "unknown"


async def mirror_status_for(
    session: AsyncSession, integration_ids: Iterable[int], viewer: User
) -> dict[int, IssueMirrorStatus]:
    """``{integration id: status}`` for *integration_ids* as *viewer* may read it, in one statement.

    The latest mirrored issue is the latest one *viewer* may see: a private
    issue is never named to a manager without ``view_private_issues``.
    """
    ids = list(dict.fromkeys(integration_ids))
    if not ids:
        return {}
    from specivo.services.issue_service import IssueService

    visible = await IssueService().visible_issues_clause(session, viewer)
    if visible is None:  # documented as never None; fail closed anyway
        visible = false()
    integration = RepositoryIntegration.__table__.alias("i")
    delivery = RepositoryDelivery.__table__.alias("d")
    since = utcnow() - timedelta(days=_DROPPED_DAYS)

    last_issue = (
        select(
            func.json_build_object(
                "key",
                func.concat(Issue.project_key, "-", Issue.sequence_number),
                "created_at",
                Issue.created_at,
            )
        )
        .select_from(MirroredIssue)
        .join(Issue, Issue.id == MirroredIssue.issue_id)
        .where(MirroredIssue.integration_id == integration.c.id, visible)
        .order_by(MirroredIssue.created_at.desc(), MirroredIssue.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    last_failure = (
        select(func.json_build_object("at", delivery.c.processed_at, "reason", delivery.c.reason))
        .where(
            delivery.c.integration_id == integration.c.id,
            delivery.c.event.in_(MIRROR_EVENTS),
            delivery.c.status == DELIVERY_FAILED,
        )
        .order_by(delivery.c.processed_at.desc().nulls_last(), delivery.c.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    d2 = RepositoryDelivery.__table__.alias("d2")
    counts = (
        select(
            func.json_build_object(
                "waiting",
                func.count().filter(d2.c.status == DELIVERY_ACCEPTED),
                "dropped",
                func.count().filter(
                    and_(
                        d2.c.status == DELIVERY_IGNORED,
                        d2.c.reason == REASON_BACKLOG_FULL,
                        d2.c.received_at >= since,
                    )
                ),
            )
        )
        .where(d2.c.integration_id == integration.c.id, d2.c.event.in_(MIRROR_EVENTS))
        .scalar_subquery()
    )
    rows = await session.execute(
        select(integration.c.id, last_issue, last_failure, counts).where(integration.c.id.in_(ids))
    )
    return {int(row[0]): _status(row[1], row[2], row[3]) for row in rows}


def _status(last_issue: dict | None, last_failure: dict | None, counts: dict | None) -> IssueMirrorStatus:
    counts = counts or {}
    failure = None
    if last_failure and last_failure.get("at"):
        failure = IssueMirrorFailureOut(at=last_failure["at"], reason=last_failure.get("reason") or _UNKNOWN_REASON)
    return IssueMirrorStatusOut(
        last_issue=IssueMirrorLastIssueOut.model_validate(last_issue) if last_issue else None,
        last_failure=failure,
        waiting=int(counts.get("waiting") or 0),
        dropped=int(counts.get("dropped") or 0),
    )


__all__ = ("IssueMirrorStatus", "mirror_status_for")
