"""The mail about client requests that wait too long or were assigned, for ``conversation`` notification rows.

Built when it is sent, like every notification mail
(:mod:`specivo.services.notification_email`): nobody is mailed who may not
open the chat by then, has no address, or switched this mail off; nor about
requests that were answered, or given to somebody else, meanwhile. The mail
names the chat and says how many requests there are, never what they say or who wrote them.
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
from specivo.core.app_url import absolute_url
from specivo.core.i18n import gettext as _
from specivo.models.notification import Notification, NotificationCategory
from specivo.models.user import User
from specivo.services.channels.base import NotificationPayload
from specivo.services.conversation_urls import chat_url
from specivo.services.notification_email_payload import render_email
from specivo.services.notification_preferences import resolve_channels
from specivo.services.notification_render_chats import CHAT_SUBJECT, Counts, counts_of, still_held, visible_chats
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
    url: str
    counts: Counts

    def payload(self) -> NotificationPayload:
        """In the active locale (wrap in ``recipient_locale``)."""
        lead = self.counts.title()
        subject = tpl.REQUESTS_EMAIL_SUBJECT if self.counts.overdue else tpl.REQUESTS_ASSIGNED_EMAIL_SUBJECT
        body = {
            "lead": lead,
            "chat_title": self.chat_title,
            "chat_ref": self.chat_ref,
            "project_name": self.project_name,
            "url": self.url,
            "link_label": _("Open the chat"),
        }
        return NotificationPayload(
            event_type=CHAT_SUBJECT,
            entity_type=CHAT_SUBJECT,
            entity_id=self.conversation_id,
            project_id=self.project_id,
            project_key=self.project_key,
            actor_name="",
            actor_id=0,
            title=subject.format(project=self.project_key, chat=self.chat_title),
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
    held = await still_held(session, rows)
    out: dict[int, tuple[str, str | None, ChatMail]] = {}
    for user in people:
        if can_be_mailed(user):
            theirs = [row for row in rows if row.user_id == user.id]
            try:
                mails = await _of_user(session, user, theirs, held)
            except SQLAlchemyError:  # the transaction is lost anyway
                raise
            except Exception:  # one person's mail must not hold back the others'
                logger.exception("Could not build the chat mails of user %s; they are skipped", user.id)
                continue
            out |= {row_id: (user.email, user.language, mail) for row_id, mail in mails.items()}
    return out


async def _of_user(
    session: AsyncSession, user: User, rows: Sequence[Notification], held: conversations.chat_reminders.Held
) -> dict[int, ChatMail]:
    chats = await visible_chats(session, user, rows)
    out: dict[int, ChatMail] = {}
    for row in rows:
        counts = counts_of(row, held)
        found = chats.get(row.conversation_id or 0)
        if not counts or found is None:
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
            url=absolute_url(chat_url(project.key, chat.number, counts.first)),
            counts=counts,
        )
    return out
