"""Notifications about client requests that wait too long: one row per person and chat.

``conversations.chat_reminders`` decides who is told of which requests, and
only names people who may open the chat; this module writes it down and
takes it back. A row holds ids only: the chat, and its requests in
``data["requests"]``. What it says is put together for each reader
(``notification_render_chats``, ``notification_email_chats``), and a reader
who may not open the chat any more neither gets nor counts it
(``notification_store.reader_inbox_clause``).

A request that waits no more leaves the rows; a row without any is done.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.utils import utcnow
from specivo.models.notification import Notification, NotificationCategory, NotificationKind, NotificationReason
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import LiveEvent, user_topic
from specivo.realtime.publisher import publish
from specivo.services.notification_preferences import resolve_channels
from specivo.services.notification_writer import Candidate, RowSpec, row_for, store


async def write(session: AsyncSession, reminders: conversations.chat_reminders.Reminders) -> int:
    """Tell the people of *reminders*, by their preferences; how many get a row."""
    # Their rows are locked without waiting: who deletes an account waits for the chat this holds.
    present = await _lock_people(session, reminders)
    if not present:
        return 0
    users = list(await session.scalars(select(User).where(User.id.in_(present)).order_by(User.id)))
    direct = NotificationCategory.DIRECT.value
    channels = await resolve_channels(session, reminders.project_id, {(user.id, direct) for user in users})
    rows = []
    for user in users:
        told = reminders.told[user.id]
        reason = NotificationReason.REQUEST_ESCALATED if told.escalated else NotificationReason.REQUEST_OVERDUE
        template = RowSpec(
            user_id=user.id,
            kind=NotificationKind.CONVERSATION,
            reason=reason,
            project_id=reminders.project_id,
            issue_id=None,
            journal_id=None,
            actor_id=None,
            at=utcnow(),
            conversation_id=reminders.conversation_id,
            request_ids=told.request_ids,
        )
        row = row_for(template, user, Candidate(NotificationKind.CONVERSATION, reason), channels, automation=False)
        if row is not None:
            rows.append(row)
    await store(session, rows)
    return len(rows)


async def _lock_people(session: AsyncSession, reminders: conversations.chat_reminders.Reminders) -> list[int]:
    rows = await session.scalars(
        select(User.id)
        .where(User.id.in_(sorted(reminders.told)))
        .order_by(User.id)
        .with_for_update(read=True, key_share=True, skip_locked=True)
    )
    return list(rows)


async def settle(session: AsyncSession, conversation_id: int, request_ids: Sequence[int]) -> None:
    """These requests of the chat wait no more: they leave the rows, and a row without any is done."""
    gone = sorted(set(request_ids))
    if not gone:
        return
    names_one = or_(*(Notification.data.contains({"requests": [i]}) for i in gone))
    rows = await session.scalars(
        select(Notification)
        .where(Notification.conversation_id == conversation_id, names_one)
        .order_by(Notification.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    changed = list(rows)
    now = utcnow()
    for row in changed:
        left = [i for i in row.data["requests"] if i not in gone]
        row.data = {**row.data, "requests": left}  # a new dict: the column notices no change inside one
        if not left:
            row.done_at, row.read_at = row.done_at or now, row.read_at or now
    await session.flush()
    _announce(session, [(row.user_id, row.id) for row in changed], "done")


async def forget_chat(session: AsyncSession, conversation_id: int) -> None:
    """The chat is deleted: so is what people were told of it."""
    gone = await session.execute(
        delete(Notification)
        .where(Notification.conversation_id == conversation_id)
        .returning(Notification.user_id, Notification.id)
        .execution_options(synchronize_session=False)
    )
    _announce(session, gone.tuples().all(), "updated")


def _announce(session: AsyncSession, rows: Sequence[tuple[int, int]], reason: str) -> None:
    for user_id, notification_id in rows:
        publish(
            session,
            LiveEvent(
                type=MessageType.NOTIFICATION_CHANGED,
                topics=(user_topic(user_id),),
                payload={"reason": reason, "notification_id": notification_id},
            ),
        )


conversations.register_deleted(forget_chat)
