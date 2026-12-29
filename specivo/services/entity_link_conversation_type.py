"""Chats as items of the link graph: ``chat:ACME/7``, a message of one ``chat:ACME/7#p34``.

A node of type ``conversation``: its title, status and latest message
(``date``). Who may see it is the conversations' one rule
(``specivo.conversations.access``). A meeting
keeps its own type (``meeting:ACME/12``). The edges are
``entity_link_conversations``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, PermissionDeniedError
from specivo.core.sql_ids import id_in
from specivo.models.project import Project
from specivo.services.entity_link_item_base import NumberedType, VisibilityReader
from specivo.services.entity_link_refs import ANCHOR_PASSAGE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.services.entity_link_model import LinkNode, NodeKey

CONVERSATION = "conversation"


def chat_ref(project_key: str, number: int, message: int | None = None) -> str:
    """``chat:ACME/7``, or ``chat:ACME/7#p34`` for its message 34."""
    ref = conversations.format_ref(conversations.KIND_CHAT, project_key, number)
    return ref if message is None else f"{ref}#p{message}"


class ConversationType(NumberedType):
    """A chat; see the module docstring."""

    name = CONVERSATION
    scheme = "chat"
    expands = True
    rootable = True
    anchor_kinds = frozenset({ANCHOR_PASSAGE})

    @override
    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        from specivo.services.conversation_lookup import find_chat

        project_key, number = parsed
        try:
            _project, chat = await find_chat(session, project_key, number, user)
        except NotFoundError, PermissionDeniedError, AnonymousAccessDeniedError:
            raise NotFoundError(f"Chat {chat_ref(project_key, number)!r} not found") from None
        return (CONVERSATION, chat.id)

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        return set(await conversations.chat_graph.visible_chats(reader.session, reader.user, ids))

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.conversation_urls import chat_url
        from specivo.services.entity_link_model import LinkNode

        chats = await conversations.chat_graph.chats_by_ids(session, ids)
        rows = await session.execute(
            select(Project.id, Project.key).where(id_in(Project.id, {chat.project_id for chat in chats}))
        )
        keys = dict(rows.tuples().all())
        return {
            (CONVERSATION, chat.id): LinkNode(
                chat_ref(keys[chat.project_id], chat.number),
                CONVERSATION,
                chat.title,
                chat.status,
                chat_url(keys[chat.project_id], chat.number),
                keys[chat.project_id],
                date=chat.last_message_at,
            )
            for chat in chats
            if chat.project_id in keys
        }
