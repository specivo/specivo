"""Notifications about client requests that wait too long or were assigned: one row per person and chat.

``conversations.chat_reminders`` decides who is told of which requests, and
only names people who may open the chat; this module writes it down and
takes it back. A row holds ids only: the chat, its requests that wait too
long in ``data["requests"]``, and those assigned to the person in
``data["assigned"]``. What it says is put together for each reader
(``notification_render_chats``, ``notification_email_chats``), and a reader
who may not open the chat any more neither gets nor counts it
(``notification_store.reader_inbox_clause``).

A request that waits no more leaves the rows, as one that is assigned to
somebody else leaves ``assigned``; a row without any is done.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.utils import utcnow
from specivo.models.notification import (
    REQUEST_KEYS,
    Notification,
    NotificationCategory,
    NotificationKind,
    NotificationReason,
)
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import LiveEvent, user_topic
from specivo.realtime.publisher import publish
from specivo.services.notification_preferences import resolve_channels
from specivo.services.notification_writer import REASON_RANK, Candidate, RowSpec, is_automation, row_for, store


@dataclass(frozen=True, slots=True)
class _News:
    """What one person is told now: ids of requests by ``data`` key, and why."""

    reason: NotificationReason
    requests: dict[str, list[int]]


async def write(session: AsyncSession, reminders: conversations.chat_reminders.Reminders) -> int | None:
    """Tell the people of *reminders*, by their preferences; how many get a row.

    None when somebody else holds one of their accounts: undo the whole
    reminder and try again later. Waiting is no option, as who deletes an
    account waits for the chat this holds.
    """
    users = await _lock_people(session, reminders)
    if users is None:
        return None
    news = {
        user_id: _News(
            NotificationReason.REQUEST_ESCALATED if told.escalated else NotificationReason.REQUEST_OVERDUE,
            {"requests": told.request_ids},
        )
        for user_id, told in reminders.told.items()
    }
    return await _tell(session, reminders.conversation_id, reminders.project_id, users, news)


async def write_assigned(
    session: AsyncSession, chat: conversations.ConversationRef, request_id: int, assignee_id: int, actor_id: int
) -> None:
    """Tell *assignee_id*, whose account the caller has locked, that the request is theirs."""
    people = {user.id: user for user in await session.scalars(select(User).where(User.id.in_({assignee_id, actor_id})))}
    news = _News(NotificationReason.REQUEST_ASSIGNED, {"assigned": [request_id]})
    await _tell(
        session, chat.id, chat.project_id, [people[assignee_id]], {assignee_id: news}, actor=people.get(actor_id)
    )


async def _tell(
    session: AsyncSession,
    conversation_id: int,
    project_id: int,
    users: Sequence[User],
    news: Mapping[int, _News],
    *,
    actor: User | None = None,
) -> int:
    """Write the row of each of *users*, together with what they were told before; how many get one."""
    direct = NotificationCategory.DIRECT.value
    channels = await resolve_channels(session, project_id, {(user.id, direct) for user in users})
    in_app = [user.id for user in users if channels[(user.id, direct)][0]]
    seen = await _take_read_rows(session, conversation_id, in_app)
    rows = []
    for user in users:
        reason, requests = _with_seen(news[user.id], seen[user.id])
        spec = RowSpec(
            user_id=user.id,
            kind=NotificationKind.CONVERSATION,
            reason=reason,
            project_id=project_id,
            issue_id=None,
            journal_id=None,
            actor_id=None,  # never shown; and naming the actor would lock their account after the chat
            at=utcnow(),
            conversation_id=conversation_id,
            requests=requests,
        )
        row = row_for(spec, user, Candidate(spec.kind, spec.reason), channels, automation=is_automation(actor))
        if row is not None:
            rows.append(row)
    await store(session, rows)
    return len(rows)


def _with_seen(news: _News, seen: Sequence[Notification]) -> tuple[str, dict[str, list[int]]]:
    """The reason and the requests of the row that replaces the rows *seen*."""
    reason = min([news.reason, *(row.reason for row in seen)], key=REASON_RANK.__getitem__)
    ids = {
        key: {*news.requests.get(key, ()), *(i for row in seen for i in row.data.get(key, ()))} for key in REQUEST_KEYS
    }
    return reason, {key: sorted(found) for key, found in ids.items() if found}


async def _lock_people(
    session: AsyncSession, reminders: conversations.chat_reminders.Reminders
) -> Sequence[User] | None:
    """The accounts to tell, kept from being deleted meanwhile; None when one is locked by somebody else."""
    these = select(User).where(User.id.in_(sorted(reminders.told))).order_by(User.id)
    users = list(await session.scalars(these.with_for_update(read=True, key_share=True, skip_locked=True)))
    there = await session.scalar(select(func.count()).where(User.id.in_(sorted(reminders.told))))
    return users if len(users) == there else None


async def _take_read_rows(
    session: AsyncSession, conversation_id: int, user_ids: Sequence[int]
) -> dict[int, list[Notification]]:
    """The rows about the chat people have read but not dealt with, by person, deleted: the new row replaces them.

    One read at this very moment is missed, and stays next to the new row until the next reminder.
    """
    rows = await session.scalars(
        select(Notification)
        .where(
            Notification.conversation_id == conversation_id,
            Notification.user_id.in_(user_ids),
            Notification.read_at.is_not(None),
            Notification.done_at.is_(None),
        )
        .order_by(Notification.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    seen: dict[int, list[Notification]] = defaultdict(list)
    for row in rows:
        seen[row.user_id].append(row)
        await session.delete(row)
    await session.flush()
    return seen


async def settle(
    session: AsyncSession, conversation_id: int, reminders: Collection[int], assignments: Collection[int]
) -> None:
    """These reminders and assignments of the chat hold no more: they leave the rows, and a row without any is done."""
    gone = {"requests": set(reminders), "assigned": set(assignments)}
    of_chat = Notification.conversation_id == conversation_id
    # Looked at first without a lock: most changes of a request are about nothing anybody was told.
    in_use = await session.scalars(select(Notification.data).where(of_chat, Notification.done_at.is_(None)))
    if not any(_names(data, gone) for data in in_use):
        return
    # All rows of the chat, not only those that name the requests: somebody may be merging two of them.
    rows = await session.scalars(
        select(Notification)
        .where(of_chat)
        .order_by(Notification.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    changed = [row for row in rows if _names(row.data, gone)]
    now = utcnow()
    told = []
    for row in changed:
        left = {key: [i for i in row.data[key] if i not in ids] for key, ids in gone.items() if key in row.data}
        row.data = {**row.data, **left}  # a new dict: the column notices no change inside one
        if not any(left.values()):
            row.done_at, row.read_at = row.done_at or now, row.read_at or now
        told.append((row.user_id, row.id, "updated" if any(left.values()) else "done"))
    await session.flush()
    await _announce(session, conversation_id, told)


def _names(data: Mapping[str, Any], gone: Mapping[str, set[int]]) -> bool:
    return any(ids.intersection(data.get(key, ())) for key, ids in gone.items())


async def forget_chat(session: AsyncSession, conversation_id: int) -> None:
    """The chat is about to be deleted: so is what people were told of it."""
    gone = await session.execute(
        delete(Notification)
        .where(Notification.conversation_id == conversation_id)
        .returning(Notification.user_id, Notification.id)
        .execution_options(synchronize_session=False)
    )
    await _announce(session, conversation_id, [(user_id, row_id, "updated") for user_id, row_id in gone])


async def _announce(session: AsyncSession, conversation_id: int, rows: Sequence[tuple[int, int, str]]) -> None:
    """Tell open pages of the changed rows; not those of people who may not open the chat any more."""
    chat = (await conversations.conversations_by_ids(session, {conversation_id})).get(conversation_id) if rows else None
    if chat is None:
        return
    readers = await conversations.chat_reminders.readers(session, chat)
    for user_id, notification_id, reason in rows:
        if user_id in readers:
            event = LiveEvent(
                type=MessageType.NOTIFICATION_CHANGED,
                topics=(user_topic(user_id),),
                payload={"reason": reason, "notification_id": notification_id},
            )
            publish(session, event)


conversations.register_deleted(forget_chat)
