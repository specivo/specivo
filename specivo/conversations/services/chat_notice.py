"""What a chat was told about its recording, and the gate on ingest that waits for it.

The gate
    With the source's setting ``require_notice`` (the default) a chat takes
    only deletions until its bot reported a notice, whether it could pin it
    or not (``notice_required``). It is decided under the source's and the
    chat's row locks, like a pause. A chat connected before notices existed
    was told nothing, so it waits too; the messages it has stay.
Before the first notice
    What was written before the *first* notice was posted is not recorded
    either, however late it is sent (``dropped``, ``before_notice``): nobody
    was told then. The same goes for reactions and for who joined or left. An
    edit of a message Specivo has already counts.
Which reports count
    A notice Specivo can have given out, filled in, and not posted before its
    text existed: otherwise a wrong time would let in old messages. The first
    notice of a chat has to be the active version, so that nobody new is told
    something outdated.
A new text
    never stops a chat: it shows ``out_of_date`` until its bot reports the
    new version, and later messages are taken all the time.

Which notice is the chat's: the one posted last, whatever order the reports
come in (of two posted at the same time, the one reported last); a report
about the same message again changes whether it is pinned.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.policy import EVENT_NOTICE_POSTED
from specivo.conversations.schemas.ingest import (
    EventOut,
    FieldProblem,
    MemberEvent,
    MessageEvent,
    NoticeEvent,
    ReactionEvent,
)
from specivo.conversations.schemas.notice import ChatNoticeOut, NoticeState
from specivo.conversations.services import notice_texts
from specivo.conversations.services.ingest_batch import DUPLICATE, INVALID, STALE, UPDATED, AnyEvent, Batch

if TYPE_CHECKING:
    from specivo.models.user import User

REASON_BEFORE_NOTICE = "before_notice"
#: How far the clocks of the platform and of this server may differ.
CLOCKS_APART = timedelta(minutes=5)


def is_missing(chat: Conversation, *, required: bool) -> bool:
    """Whether the chat takes no messages because nobody was told."""
    return required and chat.first_notice_at is None


def came_before(batch: Batch, event: AnyEvent) -> bool:
    """Whether *event* is something new from before anybody was told; see the module docstring."""
    if isinstance(event, MessageEvent):
        return event.external_id not in batch.keys and is_untold(batch, event.occurred_at)
    return isinstance(event, MemberEvent | ReactionEvent) and is_untold(batch, event.occurred_at)


def is_untold(batch: Batch, at: datetime) -> bool:
    """Whether the people of the chat had to be told, and were not yet *at* that time."""
    told = batch.conversation.first_notice_at
    return batch.notice_required and told is not None and at < told


async def _problem(batch: Batch, event: NoticeEvent) -> FieldProblem | None:
    text = await notice_texts.find_given(batch.session, event.language, event.version)
    if text is None:
        return FieldProblem(field="version", message="There is no notice of this language and version")
    if batch.conversation.first_notice_at is None and not text.active:
        return FieldProblem(field="version", message="There is a newer notice: get it, post it and report that one")
    if event.occurred_at < text.created_at - CLOCKS_APART:
        return FieldProblem(field="occurred_at", message="The notice is older than its text")
    return None


async def take(batch: Batch, out: EventOut, event: NoticeEvent) -> EventOut:
    """Store that a notice was posted, or is pinned now or no longer."""
    session, chat = batch.session, batch.conversation
    problem = await _problem(batch, event)
    if problem is not None:
        out.result, out.errors = INVALID, [problem]
        return out
    posted: dict[str, Any] = {
        "notice_language": event.language,
        "notice_version": event.version,
        "notice_posted_at": event.occurred_at,
        "notice_pinned": event.pinned,
        "notice_external_id": event.external_id,
    }
    first: datetime = min(chat.first_notice_at or event.occurred_at, event.occurred_at)
    older = chat.notice_posted_at is not None and event.occurred_at < chat.notice_posted_at
    if older and event.external_id != chat.notice_external_id:
        out.result = STALE
        posted = {}
    elif all(getattr(chat, name) == value for name, value in posted.items()):
        out.result = DUPLICATE
        return out
    else:
        out.result = UPDATED
        batch.notice_changed = True
    earlier = chat.first_notice_at is None or first < chat.first_notice_at
    if earlier or (out.result == UPDATED and _is_another(chat, posted)):
        batch.notices.append(
            {"language": event.language, "version": event.version, "posted_at": _iso(event.occurred_at)}
        )
    # The bot's own, like the platform's facts: nobody's open edit of the chat goes stale.
    await session.execute(
        update(Conversation)
        .where(Conversation.id == chat.id)
        .values(**posted, first_notice_at=first, updated_at=Conversation.updated_at)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(chat)
    return out


def _is_another(chat: Conversation, posted: dict[str, Any]) -> bool:
    """Whether more than the pin differs from the chat's notice."""
    return any(getattr(chat, name) != value for name, value in posted.items() if name != "notice_pinned")


async def report(batch: Batch, actor: User) -> None:
    """Audit what the batch said about notices, in one row, and tell the open pages of a change."""
    session, chat = batch.session, batch.conversation
    journal = ports.journal()
    if batch.notice_changed or batch.notices:
        details: dict[str, Any] = {
            "language": chat.notice_language,
            "version": chat.notice_version,
            "pinned": chat.notice_pinned,
            "posted_at": _iso(chat.notice_posted_at),
            "first_notice_at": _iso(chat.first_notice_at),
        }
        if batch.notices:
            details |= {"source_id": batch.source.id, "reported": batch.notices}
            await journal.audit(session, chat, actor, EVENT_NOTICE_POSTED, details)
        else:  # only the pin: a bot can switch it all day
            await journal.audit_ingest(session, batch.source.id, chat, actor, EVENT_NOTICE_POSTED, details)
    if batch.notice_changed:
        await journal.changed(session, chat, actor, await access.reader_ids(session, chat), ["notice"])


def _iso(at: datetime | None) -> str | None:
    return at.astimezone(UTC).isoformat() if at is not None else None


async def shown(session: AsyncSession, chats: Sequence[Conversation]) -> dict[int, ChatNoticeOut]:
    """What each of *chats* shows of its notice, by conversation id."""
    languages = {c.notice_language for c in chats if c.notice_language is not None}
    active = await notice_texts.active_versions(session, languages)
    return {
        c.id: ChatNoticeOut(
            state=_state(c, active), language=c.notice_language, version=c.notice_version, posted_at=c.notice_posted_at
        )
        for c in chats
    }


def _state(chat: Conversation, active: dict[str, int]) -> NoticeState:
    if chat.notice_language is None:
        return "none"
    if active.get(chat.notice_language) != chat.notice_version:
        return "out_of_date"
    return cast("NoticeState", "pinned" if chat.notice_pinned else "posted")
