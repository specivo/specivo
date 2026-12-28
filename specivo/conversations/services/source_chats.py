"""The chats of a source: connecting one with a code, what the platform says about it, and the bot's cursors.

Connecting
    The bot reports a chat. Without a usable code an unknown chat is 404
    ``chat_not_connected`` and nothing about it is stored; a code that is
    unknown, used, expired or whose maker may no longer connect chats is 422
    ``connect_code_invalid`` for all of them alike. With a good code a
    conversation is made in the code's project, with its access and client;
    the person who made the code is its author and first owner. Reports of a
    connected chat only update the facts; a code sent along is used up, since
    everybody in the chat has seen it.
    Locks, in this order: the code's maker, the source (one connect of a
    source at a time), the project, the code.
Facts
    Title, type, ``can_read_all`` and member count, as the platform has them.
    The conversation's title follows the platform's until somebody renames it
    in Specivo.
Cursors
    A small object per chat the bot keeps its reading position in, stored
    only when the bot names the current one (409 ``cursor_conflict``).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import (
    FACT_TITLE_ERASED,
    KIND_CHAT,
    ORIGIN_PERSON,
    ROLE_OWNER,
    Conversation,
    ConversationMember,
)
from specivo.conversations.models.source import ConnectCode, Source
from specivo.conversations.policy import EVENT_CONVERSATION_CONNECTED, EVENT_CONVERSATION_UPDATED
from specivo.conversations.schemas.conversation import TITLE_MAX
from specivo.conversations.schemas.ingest import (
    ChatSettingsOut,
    ChatUpsert,
    ConnectedChatOut,
    Cursor,
    CursorPut,
    SourceChatOut,
)
from specivo.conversations.schemas.notice import NoticeOut
from specivo.conversations.services import chat_notice, connect_codes, conversation_service, ingest_access, notice_texts
from specivo.conversations.services.source_service import settings_of
from specivo.conversations.transcripts.text import normalize
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User


async def upsert_chat(
    session: AsyncSession, source_id: int, external_chat_id: str, data: ChatUpsert, actor: User
) -> tuple[ConnectedChatOut, bool]:
    """Store what the platform says about the chat, connecting it first when it is new; whether it was."""
    source = await ingest_access.open_source(session, source_id, actor)
    chat = await ingest_access.find_chat(session, source, external_chat_id)
    created = False
    if chat is None:
        if data.connect_code is None:
            raise ingest_access.chat_not_connected()
        chat, created = await _connect(session, source, external_chat_id, data.connect_code, data, actor)
    if not created:
        chat = await _update_facts(session, source, external_chat_id, _facts(data), actor)
        if data.connect_code is not None:
            await connect_codes.void(session, data.connect_code)
    shown = (await _chats_out(session, [chat]))[0]
    settings = settings_of(source)
    return (
        ConnectedChatOut(
            **shown.model_dump(),
            settings=ChatSettingsOut(
                require_notice=settings.require_notice, on_source_delete=settings.on_source_delete
            ),
        ),
        created,
    )


async def list_chats(
    session: AsyncSession, source_id: int, actor: User, offset: int, limit: int
) -> tuple[list[SourceChatOut], int]:
    """The connected chats of the source in the projects *actor* may send messages in, oldest first."""
    source = await ingest_access.open_source(session, source_id, actor, active=False)
    projects = await session.scalars(
        select(Conversation.project_id).where(Conversation.source_id == source.id).distinct()
    )
    allowed = [pid for pid in projects.all() if await _may_send(session, actor, pid)]
    mine = (Conversation.source_id == source.id, Conversation.project_id.in_(allowed))
    total = int(await session.scalar(select(func.count()).select_from(Conversation).where(*mine)) or 0)
    rows = await session.scalars(
        select(Conversation).where(*mine).order_by(Conversation.id).offset(offset).limit(limit)
    )
    return await _chats_out(session, list(rows)), total


async def notice_for_source(session: AsyncSession, source_id: int, language: str | None, actor: User) -> NoticeOut:
    """The recording notice the source's bot posts in a chat that speaks *language*."""
    await ingest_access.open_source(session, source_id, actor, active=False)
    return await notice_texts.current(session, language)


async def read_cursor(session: AsyncSession, source_id: int, external_chat_id: str, actor: User) -> Cursor:
    source = await ingest_access.open_source(session, source_id, actor, active=False)
    chat = await ingest_access.open_chat(session, source, external_chat_id, actor)
    return Cursor.model_validate(chat.cursors)


async def store_cursor(
    session: AsyncSession, source_id: int, external_chat_id: str, data: CursorPut, actor: User
) -> Cursor:
    """Replace the chat's cursor while it still is ``data.expected`` (409 ``cursor_conflict``)."""
    source = await ingest_access.open_source(session, source_id, actor, lock_for="send")
    chat = await ingest_access.open_chat(session, source, external_chat_id, actor, locked=True)
    if Cursor.model_validate(chat.cursors) != data.expected:
        raise AppError(
            code="cursor_conflict",
            message=_("The cursor was moved meanwhile; read it again."),
            status_code=409,
            field="expected",
        )
    await _set(session, chat, cursors=data.cursor.model_dump(exclude_none=True))
    return data.cursor


# ---------------------------------------------------------------------------
# Connecting
# ---------------------------------------------------------------------------


async def _connect(
    session: AsyncSession, source: Source, external_chat_id: str, sent_code: str, data: ChatUpsert, actor: User
) -> tuple[Conversation, bool]:
    """Make the chat's conversation with *sent_code*; the one another call made meanwhile, and False."""
    found = await connect_codes.find_usable(session, sent_code)
    if found is None or found.created_by_id is None:
        raise await _code_invalid(session, source, actor)
    author_id, project_id = found.created_by_id, found.project_id
    alive = await ports.people().lock_users(session, {author_id})
    source = await ingest_access.open_source(session, source.id, actor, lock_for="connect")
    chat = await ingest_access.find_chat(session, source, external_chat_id)
    if chat is not None:
        return chat, False
    project = await ports.access().lock_project(session, project_id)
    code = await connect_codes.find_usable(session, sent_code, locked=True)
    if code is None or not project or author_id not in alive:
        raise await _code_invalid(session, source, actor)
    await ingest_access.require_ingest(session, source, actor, project_id, locked=True)
    if not await ports.access().account_holds(session, author_id, project_id, access.MANAGE):
        raise await _code_invalid(session, source, actor)
    chat = await _create(session, source, external_chat_id, code, _facts(data))
    await ports.journal().audit(
        session,
        chat,
        actor,
        EVENT_CONVERSATION_CONNECTED,
        {
            "access": chat.access,
            "status": chat.status,
            "members": 1,
            "source_id": source.id,
            "connect_code_id": code.id,
            "connected_by": author_id,
        },
    )
    await ports.journal().changed(session, chat, actor, await access.reader_ids(session, chat), ["created"])
    return chat, True


async def _code_invalid(session: AsyncSession, source: Source, actor: User) -> AppError:
    await ingest_access.refused(session, source.id, actor, ingest_access.CODE_CONNECT_CODE_INVALID)
    return AppError(
        code=ingest_access.CODE_CONNECT_CODE_INVALID,
        message=_("The code is not valid. It works once, for 30 minutes; ask for a new one."),
        status_code=422,
        field="connect_code",
    )


async def _create(
    session: AsyncSession, source: Source, external_chat_id: str, code: ConnectCode, facts: dict[str, Any]
) -> Conversation:
    chat = await conversation_service.create(
        session,
        kind=KIND_CHAT,
        project_id=code.project_id,
        author_id=code.created_by_id,
        access=code.access or settings_of(source).default_access,
        title=facts.get("title"),
    )
    now = datetime.now(UTC)
    chat.source_id = source.id
    chat.external_chat_id = external_chat_id
    chat.source_facts = facts
    if code.client_id is not None:
        client = (await ports.clients().refs(session, code.project_id, {code.client_id})).get(code.client_id)
        chat.client_id = client.id if client is not None and not client.archived else None
    chat.history_starts_at = now
    session.add(
        ConversationMember(
            conversation_id=chat.id,
            user_id=code.created_by_id,
            role=ROLE_OWNER,
            origin=ORIGIN_PERSON,
            added_by_id=code.created_by_id,
        )
    )
    code.used_at = now
    code.conversation_id = chat.id
    await session.flush()
    await session.refresh(chat)
    return chat


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------


def _facts(data: ChatUpsert) -> dict[str, Any]:
    """The facts sent, the title cleaned and cut to a conversation's title."""
    facts = data.model_dump(exclude_unset=True, exclude={"connect_code"})
    if facts.get("title") is not None:
        facts["title"] = normalize(facts["title"])[:TITLE_MAX].rstrip() or None
    return facts


async def _update_facts(
    session: AsyncSession, source: Source, external_chat_id: str, sent: dict[str, Any], actor: User
) -> Conversation:
    source = await ingest_access.open_source(session, source.id, actor, lock_for="send")
    chat = await ingest_access.open_chat(session, source, external_chat_id, actor, locked=True)
    known = chat.source_facts
    if known.get(FACT_TITLE_ERASED):
        sent = {name: value for name, value in sent.items() if name != "title"}
    facts = {**known, **sent}
    if facts == known:
        return chat
    title = facts.get("title")
    renames = title is not None and title != chat.title and chat.title == known.get("title")
    await _set(session, chat, source_facts=facts)
    if renames:
        chat.title = title
        await session.flush()
        await session.refresh(chat)
        details = {"access": chat.access, "status": chat.status, "changed": ["title"], "source_id": source.id}
        await ports.journal().audit(session, chat, actor, EVENT_CONVERSATION_UPDATED, details)
        await ports.journal().changed(session, chat, actor, await access.reader_ids(session, chat), ["title"])
    return chat


async def _set(session: AsyncSession, chat: Conversation, **values: Any) -> None:
    """Write what is the bot's own: neither the version nor the time people see on the conversation moves."""
    await session.execute(
        update(Conversation)
        .where(Conversation.id == chat.id)
        .values(**values, updated_at=Conversation.updated_at)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(chat)


# ---------------------------------------------------------------------------
# Out
# ---------------------------------------------------------------------------


async def _may_send(session: AsyncSession, actor: User, project_id: int) -> bool:
    core = ports.access()
    if not await core.module_enabled(session, project_id, KIND_CHAT):
        return False
    if not await core.has_permission(session, actor, project_id, ingest_access.INGEST):
        return False
    person = access.acts_for_person(actor)
    return person is None or await core.account_holds(session, person, project_id, ingest_access.INGEST)


async def _chats_out(session: AsyncSession, chats: Sequence[Conversation]) -> list[SourceChatOut]:
    projects = await ports.facts().facts(session, {c.project_id for c in chats})
    notices = await chat_notice.shown(session, chats)
    return [
        SourceChatOut(
            external_chat_id=c.external_chat_id or "",
            ref=access.format_ref(c.kind, projects[c.project_id].key, c.number),
            status=c.status,
            title=c.source_facts.get("title"),
            type=c.source_facts.get("type"),
            can_read_all=c.source_facts.get("can_read_all"),
            member_count=c.source_facts.get("member_count"),
            history_starts_at=c.history_starts_at,
            notice=notices[c.id],
        )
        for c in chats
        if c.project_id in projects
    ]
