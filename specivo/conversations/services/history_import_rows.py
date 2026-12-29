"""The rows of history imports: which are open, how one ends, and that its file goes with it.

Whoever ends an import deletes its file in the same transaction
(:func:`end`), so a file is there exactly as long as its import is open.
Locks: the source, the conversation, then the import's row; never another
order. :func:`end` alone may take only the last.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.history_import import (
    CANCELLED,
    DONE,
    FAILED,
    OPEN_STATES,
    HistoryImport,
    HistoryImportFile,
)
from specivo.conversations.schemas.history_import import HistoryImportOut
from specivo.core.sql_ids import id_in

ERROR_ERASURE = "erasure"


async def open_ids(session: AsyncSession) -> list[int]:
    """The imports with work left; one whose tries fail waits for the others."""
    return list(
        await session.scalars(
            select(HistoryImport.id)
            .where(HistoryImport.state.in_(OPEN_STATES))
            .order_by(HistoryImport.attempts, HistoryImport.id)
        )
    )


async def get(session: AsyncSession, import_id: int) -> HistoryImport | None:
    return await session.get(HistoryImport, import_id, populate_existing=True)


async def locked(session: AsyncSession, import_id: int) -> HistoryImport | None:
    """The import, locked; None when it is not open any more."""
    row = await session.scalar(
        select(HistoryImport)
        .where(HistoryImport.id == import_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return row if row is not None and row.state in OPEN_STATES else None


async def is_open(session: AsyncSession, conversation_id: int) -> bool:
    found = await session.scalar(
        select(HistoryImport.id).where(
            HistoryImport.conversation_id == conversation_id, HistoryImport.state.in_(OPEN_STATES)
        )
    )
    return found is not None


async def latest_out(session: AsyncSession, conversation_id: int) -> HistoryImportOut | None:
    row = await session.scalar(
        select(HistoryImport)
        .where(HistoryImport.conversation_id == conversation_id)
        .order_by(HistoryImport.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    return None if row is None else HistoryImportOut.model_validate(row)


async def file_of(session: AsyncSession, import_id: int) -> bytes | None:
    return await session.scalar(select(HistoryImportFile.content).where(HistoryImportFile.import_id == import_id))


async def end(session: AsyncSession, row: HistoryImport, error: str | None = None, *, state: str | None = None) -> None:
    """End a locked import, delete its file and audit it."""
    row.state = state or (DONE if error is None else FAILED)
    row.error = None if error is None else error[:100]
    row.finished_at = datetime.now(UTC)
    await session.flush()
    await session.execute(
        delete(HistoryImportFile)
        .where(HistoryImportFile.import_id == row.id)
        .execution_options(synchronize_session=False)
    )
    chat = await session.get(Conversation, row.conversation_id)
    if chat is not None:
        await ports.journal().audit_history_import(session, chat, row)


async def cancel(session: AsyncSession, source_ids: Collection[int], conversation_ids: Collection[int]) -> None:
    """End the open imports of these conversations and of every chat of these sources; the caller locked both."""
    rows: Sequence[HistoryImport] = (
        await session.scalars(
            select(HistoryImport)
            .join(Conversation, Conversation.id == HistoryImport.conversation_id)
            .where(
                HistoryImport.state.in_(OPEN_STATES),
                or_(id_in(Conversation.source_id, source_ids), id_in(Conversation.id, conversation_ids)),
            )
            .order_by(HistoryImport.id)
            .with_for_update(of=HistoryImport)
            .execution_options(populate_existing=True)
        )
    ).all()
    for row in rows:
        await end(session, row, ERROR_ERASURE, state=CANCELLED)
