"""What was said in the conversations of clients, as far as a reader may open them: ids, counts and times, no words.

For the client activity report of core (``services/conversation_reports.py``),
which knows the clients and their issues; the two sides meet in Python, by
client id.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.ids import id_lower_bound
from specivo.conversations.models.conversation import KIND_CHAT, KIND_EMAIL, Conversation
from specivo.conversations.models.passage import Passage, Speaker
from specivo.conversations.services.file_messages import only_in_file
from specivo.conversations.services.request_tracking import still_said
from specivo.core.sql_ids import id_in

if TYPE_CHECKING:
    from specivo.models.user import User


@dataclass(slots=True)
class ClientChats:
    """The conversations of one client that the reader may open."""

    open_ids: set[int] = field(default_factory=set)
    #: The latest message in them, whoever wrote it, a bot too.
    last_message_at: datetime | None = None


@dataclass(slots=True)
class Said:
    """Messages people wrote that are still there."""

    clients: int = 0
    staff: int = 0


async def chats_of_clients(
    session: AsyncSession, reader: User, projects: Mapping[int, Collection[int]]
) -> dict[int, ClientChats]:
    """The conversations of each client in its *projects* that the reader may open, by client id.

    A client without one has no entry, whether it has others or none: the
    caller cannot tell the two apart, and so cannot tell the reader.
    """
    opens = await access.visible_conversations_clause(session, reader)
    rows = await session.execute(
        select(
            Conversation.id,
            Conversation.client_id,
            Conversation.project_id,
            Conversation.last_message_at,
        ).where(
            opens,
            id_in(Conversation.client_id, projects),
            id_in(Conversation.project_id, {i for ids in projects.values() for i in ids}),
        )
    )
    found: dict[int, ClientChats] = {}
    for conversation_id, client_id, project_id, last_at in rows:
        if client_id is None or project_id not in projects[client_id]:
            continue
        chats = found.setdefault(client_id, ClientChats())
        chats.open_ids.add(conversation_id)
        if last_at is not None and (chats.last_message_at is None or last_at > chats.last_message_at):
            chats.last_message_at = last_at
    return found


async def said_in(
    session: AsyncSession, conversation_ids: Collection[int], since: datetime, until: datetime
) -> dict[int, Said]:
    """How many messages clients and staff wrote from *since* to *until*, by conversation.

    The caller has checked who may open them. Bots do not count, nor what the
    source itself writes, nor what only an
    export file says: it could make a silent chat look answered. Who is staff is asked now.
    """
    if not conversation_ids:
        return {}
    rows = await session.execute(
        select(Passage.conversation_id, Passage.project_id, Speaker.user_id, func.count().label("messages"))
        .join(Speaker, Speaker.id == Passage.speaker_id)
        .where(
            Passage.kind.in_((KIND_CHAT, KIND_EMAIL)),
            id_in(Passage.conversation_id, conversation_ids),
            Passage.id >= id_lower_bound(since),  # leaves out older partitions
            Passage.occurred_at.between(since, until),
            Speaker.is_bot.is_(False),
            *still_said(),
            ~only_in_file(),
        )
        .group_by(Passage.conversation_id, Passage.project_id, Speaker.user_id)
    )
    counts = rows.all()
    members = await ports.people().memberships(
        session, {row.project_id for row in counts}, {row.user_id for row in counts if row.user_id is not None}
    )
    said: dict[int, Said] = {}
    for row in counts:
        one = said.setdefault(row.conversation_id, Said())
        if (row.project_id, row.user_id) in members:
            one.staff += row.messages
        else:
            one.clients += row.messages
    return said
