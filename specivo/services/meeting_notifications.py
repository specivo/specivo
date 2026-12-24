"""Notifications about meetings: one row per user participant who may open the meeting.

Written through the notification writer's store
(``notification_writer.store``), so rows merge, count and are announced like
issue notifications. Who gets one:

- a meeting is created: its user participants;
- it changes: its user participants, with the names of the changed fields
  (no values: titles and texts never go into a row);
- people are added: they get the "added you" row (no changes listed);
- a speech job ends: whoever asked for it (an agent's person), reason ``author``
  (``speech.job_runner``).

Never the actor, never someone who may not open the meeting now
(``meeting_visibility.reader_ids``), and only when the recipient wants the
``direct`` category in the app (the in-app channel; meeting mail is not sent
yet). An automation's events follow the recipient's ``agent_activity``.
The rendered sentence, title and link are resolved per reader when the row
is read (``notification_render``).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.models.notification import NotificationCategory, NotificationKind, NotificationReason, change_entry
from specivo.models.user import User
from specivo.services.notification_preferences import resolve_channels
from specivo.services.notification_writer import RowSpec, agent_filter_allows, is_automation, store

logger = logging.getLogger(__name__)


def changes_for(fields: Sequence[str]) -> list[dict]:
    """The ``changes`` of a row: field names only."""
    return [change_entry(field, None, None) for field in fields]


async def notify(
    session: AsyncSession,
    meeting: Meeting,
    actor: User | None,
    changes_by_user: Mapping[int, list[dict]],
    readers: Collection[int],
    reason: NotificationReason = NotificationReason.PARTICIPANT,
) -> None:
    """Write a row for each user of *changes_by_user* who is a reader, is not the actor and wants it in the app.

    Never raises for a rule problem (logged); a database error is raised, as
    the transaction is lost anyway.
    """
    try:
        await _notify(session, meeting, actor, changes_by_user, readers, reason)
    except DBAPIError:
        raise
    except Exception:  # notifications never fail the change itself
        logger.exception("Could not write notifications for meeting %s", meeting.id)


async def _recipients(
    session: AsyncSession, candidates: Collection[int], readers: Collection[int], actor_id: int | None
) -> list[User]:
    wanted = sorted(uid for uid in candidates if uid in readers and uid != actor_id)
    if not wanted:
        return []
    return list((await session.execute(select(User).where(User.id.in_(wanted)).order_by(User.id))).scalars())


async def _notify(
    session: AsyncSession,
    meeting: Meeting,
    actor: User | None,
    changes_by_user: Mapping[int, list[dict]],
    readers: Collection[int],
    reason: NotificationReason,
) -> None:
    actor_id = actor.id if actor is not None else None
    users = await _recipients(session, list(changes_by_user), readers, actor_id)
    if not users:
        return
    direct = NotificationCategory.DIRECT.value
    channels = await resolve_channels(session, meeting.project_id, {(u.id, direct) for u in users})
    automation = is_automation(actor)

    def wants(user: User) -> bool:
        in_app, _email = channels[(user.id, direct)]
        return in_app and (not automation or agent_filter_allows(user, direct))

    now = utcnow()
    rows = [
        RowSpec(
            user_id=user.id,
            kind=NotificationKind.MEETING,
            reason=reason,
            project_id=meeting.project_id,
            issue_id=None,
            meeting_id=meeting.id,
            journal_id=None,
            actor_id=actor_id,
            at=now,
            changes=list(changes_by_user[user.id]),
        )
        for user in users
        if wants(user)
    ]
    await store(session, rows)
