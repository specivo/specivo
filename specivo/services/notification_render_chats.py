"""Render ``conversation`` notification rows: client requests of a chat that wait too long.

A row stores ids only. The chat's name and ref, the project and how many
requests it is about are resolved when the row is read, and only when the
reader (an agent's person too) may open the chat now; otherwise the row is
"An item you can no longer access". Never a message, nor who wrote it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core import notification_templates as tpl
from specivo.models.notification import Notification
from specivo.models.project import Project
from specivo.models.user import User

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
    waiting = await conversations.chat_reminders.still_told_of(session, {i for row in opened for i in requests_of(row)})
    return [
        view if row.conversation_id is None else _chat_view(view, row, chats.get(row.conversation_id), waiting)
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


def requests_of(row: Notification) -> list[int]:
    return [i for i in (row.data or {}).get("requests") or [] if type(i) is int]


def title_of(count: int) -> str:
    return tpl.REQUESTS_OVERDUE.format(count=count) if count else str(tpl.REQUESTS_SETTLED)


def _chat_view(
    view: NotificationView,
    row: Notification,
    found: tuple[conversations.Conversation, Project] | None,
    waiting: set[int],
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
    view.subject = SubjectView(
        ref=ref,
        title=chat.title or ref,
        url="",  # chats have no page yet
        type=CHAT_SUBJECT,
    )
    view.title = title_of(len(waiting.intersection(requests_of(row))))
    return view
