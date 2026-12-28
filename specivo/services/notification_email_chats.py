"""The mail about client requests that wait too long, for ``conversation`` notification rows.

Built when it is sent, like every notification mail
(:mod:`specivo.services.notification_email`): nobody is mailed who may not
open the chat by then, has no address, or switched this mail off; nor about
requests that were answered meanwhile. The mail names the chat and says how
many requests wait, never what they say or who wrote them.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core import notification_templates as tpl
from specivo.models.notification import Notification, NotificationCategory
from specivo.models.user import User
from specivo.services.channels.base import NotificationPayload
from specivo.services.notification_email_payload import render_email
from specivo.services.notification_preferences import resolve_channels
from specivo.services.notification_render_chats import CHAT_SUBJECT, requests_of, title_of, visible_chats
from specivo.services.permission_service import clear_role_cache

logger = logging.getLogger(__name__)

_DIRECT = NotificationCategory.DIRECT.value


@dataclass(frozen=True, slots=True)
class ChatMail:
    conversation_id: int
    project_id: int
    project_key: str
    project_name: str
    chat_ref: str
    chat_title: str
    count: int

    def payload(self) -> NotificationPayload:
        """In the active locale (wrap in ``recipient_locale``)."""
        lead = title_of(self.count)
        body = {
            "lead": lead,
            "chat_title": self.chat_title,
            "chat_ref": self.chat_ref,
            "project_name": self.project_name,
        }
        return NotificationPayload(
            event_type=CHAT_SUBJECT,
            entity_type=CHAT_SUBJECT,
            entity_id=self.conversation_id,
            project_id=self.project_id,
            project_key=self.project_key,
            actor_name="",
            actor_id=0,
            title=tpl.REQUESTS_EMAIL_SUBJECT.format(project=self.project_key, chat=self.chat_title),
            body_plain=lead,
            body_html=render_email("chat_requests.html", **body),
            body_text=render_email("chat_requests.txt", **body),
            event_text=lead,
        )


async def build(session: AsyncSession, rows: Sequence[Notification]) -> dict[int, tuple[str, str | None, ChatMail]]:
    """``{row id: (address, language, mail)}`` for those of *rows* (which still want mail) to be mailed now."""
    from specivo.services.notification_email import can_be_mailed

    rows = [row for row in rows if row.event_count > row.emailed_event_count]
    if not rows:
        return {}
    clear_role_cache(session)
    people = await session.scalars(
        select(User).where(User.id.in_({row.user_id for row in rows})).execution_options(populate_existing=True)
    )
    waiting = await conversations.chat_reminders.still_told_of(session, {i for row in rows for i in requests_of(row)})
    out: dict[int, tuple[str, str | None, ChatMail]] = {}
    for user in people:
        if can_be_mailed(user):
            theirs = [row for row in rows if row.user_id == user.id]
            try:
                mails = await _of_user(session, user, theirs, waiting)
            except SQLAlchemyError:  # the transaction is lost anyway
                raise
            except Exception:  # one person's mail must not hold back the others'
                logger.exception("Could not build the chat mails of user %s; they are skipped", user.id)
                continue
            out |= {row_id: (user.email, user.language, mail) for row_id, mail in mails.items()}
    return out


async def _of_user(
    session: AsyncSession, user: User, rows: Sequence[Notification], waiting: set[int]
) -> dict[int, ChatMail]:
    chats = await visible_chats(session, user, rows)
    out: dict[int, ChatMail] = {}
    for row in rows:
        count = len(waiting.intersection(requests_of(row)))
        found = chats.get(row.conversation_id or 0)
        if not count or found is None:
            continue
        chat, project = found
        channels = await resolve_channels(session, project.id, {(user.id, _DIRECT)})
        if not channels[(user.id, _DIRECT)][1]:
            continue
        ref = conversations.format_ref(chat.kind, project.key, chat.number)
        out[row.id] = ChatMail(
            conversation_id=chat.id,
            project_id=project.id,
            project_key=project.key,
            project_name=project.name,
            chat_ref=ref,
            chat_title=chat.title or ref,
            count=count,
        )
    return out
