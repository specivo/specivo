"""Who may send for a source: the checks of every call of a bot service.

A bot reads nothing in Specivo, so the reader's rule
(:mod:`specivo.conversations.access`) does not fit it. Instead:

1. the caller is the source's own service account; anybody else gets the 404
   of a source that does not exist;
2. the source is not paused (409 ``source_paused``);
3. the chat is connected (404 ``chat_not_connected``);
4. the conversations module is on in the chat's project (404) and the caller
   holds ``ingest_conversations`` there, within its key's project limit
   (403); a service account that works for a person needs that person to hold
   it too (403 ``on_behalf_of_not_permitted``);
5. to store messages, the conversation is active (409
   ``conversation_paused``, or ``conversation_archived`` so that a bot can
   tell a pause from a chat that will not open again by itself).

Then the chat has to have been told that it is recorded (422
``notice_required``, :mod:`~specivo.conversations.services.chat_notice`),
which only the write checks, since the batch itself may bring the notice.

While the source or the chat is paused, or the chat is archived, a batch may
still delete messages, because that only removes text (:func:`paused_code`,
:mod:`~specivo.conversations.services.ingest`). The other checks count then
too. A chat that is still pending takes nothing at all.

The route checks before it reads the body; the write checks again with the
source and the conversation locked, from fresh rows, so a pause or a role
taken away meanwhile refuses it. Refusals are audited
(``conversation_ingest_refused``, throttled), but not a chat that is not
connected: a bot added to a chat asks about it all the time.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import (
    KIND_CHAT,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_PENDING,
    Conversation,
)
from specivo.conversations.models.source import SOURCE_ACTIVE, Source
from specivo.conversations.policy import EVENT_INGEST_REFUSED
from specivo.conversations.services.conversation_service import lock
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.lock_timeout import local_lock_timeout

if TYPE_CHECKING:
    from specivo.models.user import User

#: The permission to send messages, as core names it.
INGEST = "ingest_conversations"

CODE_WRONG_ACCOUNT = "wrong_account"
CODE_SOURCE_PAUSED = "source_paused"
CODE_CONVERSATION_PAUSED = "conversation_paused"
CODE_CONVERSATION_ARCHIVED = "conversation_archived"
CODE_NOT_PERMITTED = "ingest_not_permitted"
CODE_CONNECT_CODE_INVALID = "connect_code_invalid"
CODE_LINK_CODE_INVALID = "link_code_invalid"
CODE_ACCOUNT_LINKED = "account_already_linked"
CODE_MODULE_OFF = "module_off"
CODE_NOTICE_REQUIRED = "notice_required"

#: How long a call waits for another call of the same chat.
LOCK_WAIT = "500ms"
_LOCK_NOT_AVAILABLE = "55P03"


def chat_not_connected() -> AppError:
    return AppError(code="chat_not_connected", message=_("This chat is not connected to a project."), status_code=404)


async def refused(
    session: AsyncSession, source_id: int, actor: User, code: str, conversation: Conversation | None = None
) -> None:
    """Audit that a call for the source was refused, and why."""
    await ports.journal().audit_ingest(session, source_id, conversation, actor, EVENT_INGEST_REFUSED, {"code": code})


async def open_source(
    session: AsyncSession, source_id: int, actor: User, *, lock_for: str | None = None, active: bool = True
) -> Source:
    """The source *actor* may send for (404), not paused (409) unless *active* is False.

    *lock_for* ``"send"`` keeps it from changing until the transaction ends;
    ``"connect"`` also lets only one chat of it be connected at a time.
    """
    stmt = select(Source).where(Source.id == source_id).execution_options(populate_existing=True)
    if lock_for is not None:
        stmt = stmt.with_for_update(read=lock_for == "send", key_share=lock_for == "connect")
    source = await session.scalar(stmt)
    if source is None or source.service_account_id != actor.id:
        if source is not None:
            await refused(session, source.id, actor, CODE_WRONG_ACCOUNT)
        raise NotFoundError(_("Source not found"))
    if active and source.status != SOURCE_ACTIVE:
        raise await paused(session, source, None, actor, CODE_SOURCE_PAUSED)
    return source


async def find_chat(session: AsyncSession, source: Source, external_chat_id: str) -> Conversation | None:
    """The conversation of the source's chat, or None while it is not connected."""
    return await session.scalar(
        select(Conversation).where(
            Conversation.source_id == source.id, Conversation.external_chat_id == external_chat_id
        )
    )


async def refresh_source_writer(
    session: AsyncSession, source: Source, actor: User, conversation: Conversation | None = None
) -> User:
    """Reload a bot, and the person it works for, after a write waits for a source, chat or code lock."""
    core = ports.access()
    try:
        actor = await core.refresh_write_actor(session, actor)
    except NotFoundError:
        await refused(session, source.id, actor, CODE_NOT_PERMITTED, conversation)
        raise
    await core.require_person(session, actor)
    return actor


async def require_ingest(
    session: AsyncSession,
    source: Source,
    actor: User,
    project_id: int,
    conversation: Conversation | None = None,
    *,
    locked: bool,
) -> None:
    """Check the module, the caller's permission, and that of the person it works for."""
    core = ports.access()
    if locked:
        actor = await refresh_source_writer(session, source, actor, conversation)
    else:
        core.forget_cached(session)
    if not await core.module_enabled(session, project_id, KIND_CHAT):
        await refused(session, source.id, actor, CODE_MODULE_OFF, conversation)
        raise access.conversation_not_found()
    if not await core.has_permission(session, actor, project_id, INGEST):
        await refused(session, source.id, actor, CODE_NOT_PERMITTED, conversation)
        raise PermissionDeniedError(_("You do not have permission to send messages to this conversation"))
    await core.require_write(session, actor, project_id, INGEST)


async def may_ingest(session: AsyncSession, actor: User, project_id: int) -> bool:
    """What :func:`require_ingest` checks, without a refusal: for a call that reaches several projects."""
    return await ports.access().module_enabled(session, project_id, KIND_CHAT) and await access.may_write(
        session, actor, project_id, INGEST
    )


async def _lock_soon(session: AsyncSession, chat: Conversation) -> Conversation:
    """The chat's lock, or 429 ``conversation_busy`` after :data:`LOCK_WAIT`.

    One call at a time writes a chat. A bot that sends many at once must not
    hold a database connection for each of them while they wait.
    """
    try:
        async with local_lock_timeout(session, LOCK_WAIT):
            return await lock(session, chat)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        raise AppError(
            code="conversation_busy",
            message=_("Another call for this chat is still running; try again."),
            status_code=429,
            headers={"Retry-After": "1"},
        ) from None


async def open_chat(
    session: AsyncSession, source: Source, external_chat_id: str, actor: User, *, locked: bool = False
) -> Conversation:
    """The connected chat *actor* may send to; with *locked* its row is locked first and read afresh."""
    chat = await find_chat(session, source, external_chat_id)
    if chat is None:
        raise chat_not_connected()
    if locked:
        chat = await _lock_soon(session, chat)
    await require_ingest(session, source, actor, chat.project_id, chat, locked=locked)
    return chat


async def paused_code(session: AsyncSession, source: Source, chat: Conversation, actor: User) -> str | None:
    """Why only deletions are taken now, None when everything is.

    409 ``conversation_paused`` for a pending chat: it takes nothing at all.
    """
    if chat.status == STATUS_PENDING:
        raise await paused(session, source, chat, actor, CODE_CONVERSATION_PAUSED)
    return pause_of(source, chat)


def pause_of(source: Source, chat: Conversation) -> str | None:
    """Why the chat takes no messages now, None when it does."""
    if chat.status == STATUS_ARCHIVED:  # before the source: it lasts longer
        return CODE_CONVERSATION_ARCHIVED
    if source.status != SOURCE_ACTIVE:
        return CODE_SOURCE_PAUSED
    return CODE_CONVERSATION_PAUSED if chat.status != STATUS_ACTIVE else None


async def notice_required(session: AsyncSession, source: Source, chat: Conversation, actor: User) -> AppError:
    """The audited 422 of a chat whose people were not told yet."""
    await refused(session, source.id, actor, CODE_NOTICE_REQUIRED, chat)
    return AppError(
        code=CODE_NOTICE_REQUIRED,
        message=_("Post the recording notice in this chat and report it before sending messages."),
        status_code=422,
    )


async def paused(session: AsyncSession, source: Source, chat: Conversation | None, actor: User, code: str) -> AppError:
    """The audited 409 *code* of a paused source, or of a conversation that is paused or archived."""
    await refused(session, source.id, actor, code, chat)
    return pause_error(code)


def pause_error(code: str) -> AppError:
    messages = {
        CODE_SOURCE_PAUSED: _("This source is paused."),
        CODE_CONVERSATION_PAUSED: _("This conversation does not take messages now."),
        CODE_CONVERSATION_ARCHIVED: _("This conversation is archived. It takes only deletions."),
    }
    return AppError(code=code, message=messages[code], status_code=409)
