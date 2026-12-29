"""The chats of a client as its page lists them: those the reader may open, and counted like that."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from specivo.conversations import api as conversations
from specivo.services import client_access
from specivo.services.conversation_urls import chat_url

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.client import Client
    from specivo.models.user import User


@dataclass(frozen=True, slots=True)
class ClientChat:
    project_key: str
    number: int
    title: str | None
    status: str
    last_message_at: datetime | None

    @property
    def url(self) -> str:
        return chat_url(self.project_key, self.number)


async def page(
    session: AsyncSession, client: Client, reader: User, offset: int, limit: int
) -> tuple[list[ClientChat], int]:
    """A page of the client's chats *reader* may open, latest activity first, and how many of them there are.

    Only in projects the client is linked to now. Nothing says that there are others.
    """
    keys = {project.id: project.key for project in await client_access.projects_with_clients(session, client.id)}
    chats, total = await conversations.chats_of_client(session, reader, client.id, keys, offset, limit)
    return [ClientChat(keys[c.project_id], c.number, c.title, c.status, c.last_message_at) for c in chats], total
