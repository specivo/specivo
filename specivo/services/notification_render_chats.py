"""Render ``conversation`` notification rows: client requests of a chat that wait too long or are the reader's.

A row stores ids only. The chat's name and ref, the project and how many
requests it is about are resolved when the row is read, and only when the
reader (an agent's person too) may open the chat now; otherwise the row is
"An item you can no longer access". Never a message, nor who wrote it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core import notification_templates as tpl
from specivo.models.notification import REQUEST_KEYS, Notification, NotificationReason
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.conversation_urls import chat_url

if TYPE_CHECKING:
    from specivo.services.notification_render import NotificationView

CHAT_SUBJECT = "conversation"

VisibleChats = dict[int, tuple[conversations.Conversation, Project]]


async def complete(
    session: AsyncSession, reader: User, views: list[NotificationView], rows: Sequence[Notification]
) -> list[NotificationView]:
    """*views* with each row about a chat completed, or made inaccessible."""
    if all(row.conversation_id is None for row in rows):
        return views
    chats = await visible_chats(session, reader, rows)
    opened = [row for row in rows if row.conversation_id in chats]
    held = await still_held(session, opened)
    return [
        view if row.conversation_id is None else _chat_view(view, row, chats.get(row.conversation_id), held)
        for view, row in zip(views, rows, strict=True)
    ]


async def visible_chats(session: AsyncSession, reader: User, rows: Sequence[Notification]) -> VisibleChats:
    """The chats *rows* are about that *reader* may open now, with their projects."""
    ids = {row.conversation_id for row in rows if row.conversation_id is not None}
    chats = await conversations.visible_conversations(session, reader, ids)
    if not chats:
        return {}
    wanted = {chat.project_id for chat in chats.values()}
    projects = {p.id: p for p in await session.scalars(select(Project).where(Project.id.in_(wanted)))}
    return {i: (chat, projects[chat.project_id]) for i, chat in chats.items() if chat.project_id in projects}


async def still_held(session: AsyncSession, rows: Sequence[Notification]) -> conversations.chat_reminders.Held:
    """What still holds of what *rows* say."""
    ids = {i for row in rows for key in REQUEST_KEYS for i in _ids(row, key)}
    return await conversations.chat_reminders.held(session, ids)


def _ids(row: Notification, key: str) -> set[int]:
    return {i for i in (row.data or {}).get(key) or [] if type(i) is int}


@dataclass(frozen=True, slots=True)
class Counts:
    """How many requests a row is about: overdue ones, and others assigned to its reader.

    ``first``: the message the earliest of them begins with; None when there is none.
    """

    overdue: int
    assigned: int
    first: int | None = None

    def __bool__(self) -> bool:
        return bool(self.overdue or self.assigned)

    def title(self) -> str:
        if not self:
            return str(tpl.REQUESTS_SETTLED)
        if not self.overdue:
            return tpl.REQUESTS_ASSIGNED.format(count=self.assigned)
        overdue = tpl.REQUESTS_OVERDUE.format(count=self.overdue)
        if not self.assigned:
            return overdue
        return tpl.REQUESTS_ALSO_ASSIGNED.format(count=self.assigned, overdue=overdue)


def counts_of(row: Notification, held: conversations.chat_reminders.Held) -> Counts:
    overdue = held.reminded & _ids(row, "requests")
    theirs = {i for i in _ids(row, "assigned") if held.assignees.get(i) == row.user_id}
    firsts = [held.firsts[i] for i in overdue | theirs]
    return Counts(len(overdue), len(theirs - overdue), min(firsts, default=None))


def _chat_view(
    view: NotificationView,
    row: Notification,
    found: tuple[conversations.Conversation, Project] | None,
    held: conversations.chat_reminders.Held,
) -> NotificationView:
    from specivo.services.notification_render import ProjectView, SubjectView

    view.actors, view.actor_count, view.changes = [], 0, []
    if found is None:
        view.accessible = False
        view.title = str(tpl.INACCESSIBLE_TITLE)
        return view
    chat, project = found
    view.accessible = True
    view.project = ProjectView(project.key, project.name)
    ref = conversations.format_ref(chat.kind, project.key, chat.number)
    counts = counts_of(row, held)
    view.subject = SubjectView(
        ref=ref,
        title=chat.title or ref,
        url=chat_url(project.key, chat.number, counts.first),
        type=CHAT_SUBJECT,
    )
    view.title = counts.title()
    if counts.assigned and not counts.overdue:  # why a row was written may be over, and this left of it
        view.reason = NotificationReason.REQUEST_ASSIGNED.value
        view.reason_label = str(tpl.REASON_LABELS[view.reason])
    return view
