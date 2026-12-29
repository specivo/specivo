"""An import against an erasure and a deletion on another connection: whoever is first, nothing erased comes back.

The rows are committed for real (``serial``) and deleted by the fixture. Who
may import is tested over REST; here the core ports are stand-ins.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import access as conversation_access
from specivo.conversations import exports, ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.erasure import ErasureBlock, ErasureRequest
from specivo.conversations.models.history_import import HistoryImport, HistoryImportFile
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Passage
from specivo.conversations.services import erasure, history_import
from specivo.core.exceptions import AppError
from tests.integration.history_world import SUPERGROUP, export, said
from tests.integration.test_chat_ingest_race import _PROJECT, source_id  # noqa: F401 - the fixture

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_ACTOR: Any = SimpleNamespace(id=9_238_002)
_FILE = export(*(said(n, by=501 if n % 2 else 777) for n in range(1, 7)))


@pytest.fixture
async def import_id(
    db_engine: AsyncEngine,
    source_id: int,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[int]:
    """An import of six messages, the first two stored by the job; every second one is of account 501."""
    monkeypatch.setattr(conversation_access, "_require_opens", AsyncMock())
    monkeypatch.setattr(history_import, "DIRECT_MESSAGES", 0)
    monkeypatch.setattr(history_import, "BATCH", 2)
    ports.journal().audit_history_import = AsyncMock()  # type: ignore[method-assign]
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        await session.execute(
            update(Conversation).where(Conversation.project_id == _PROJECT).values(external_chat_id=SUPERGROUP)
        )
        chat = (await session.scalars(select(Conversation).where(Conversation.project_id == _PROJECT))).one()
        file = await history_import.read(_FILE, datetime.now(UTC))
        row = await history_import.start(session, chat, file, _ACTOR)
        await session.commit()
        assert await history_import.take(session, row.id, _batch(0), _ACTOR)
        await session.commit()
    yield row.id
    async with AsyncSession(db_engine) as cleanup:
        await cleanup.execute(delete(ErasureBlock))
        await cleanup.execute(delete(ErasureRequest))
        await cleanup.commit()


def _batch(at: int) -> list[exports.ExportMessage]:
    return list(exports.messages(_FILE))[at : at + 2]


async def _take(db_engine: AsyncEngine, import_id: int, at: int) -> bool:
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        more = await history_import.take(session, import_id, _batch(at), _ACTOR)
        await session.commit()
        return more


async def _confirm(session: AsyncSession) -> None:
    """The erasure of account 501, up to the commit."""
    account = (await session.scalars(select(ChatIdentity).where(ChatIdentity.external_user_id == "501"))).one()
    request = await erasure.open_request(session, [account.id], [], keep_block=False, actor=_ACTOR)
    assert await erasure.confirm(session, request, _ACTOR) == []


async def _left(db_engine: AsyncEngine, import_id: int) -> tuple[str, int, int]:
    """The import's state, the files there are, and the stored passages."""
    async with AsyncSession(db_engine) as session:
        state = await session.scalar(select(HistoryImport.state).where(HistoryImport.id == import_id))
        files = await session.scalar(select(func.count()).select_from(HistoryImportFile))
        stored = await session.scalar(select(func.count()).where(Passage.project_id == _PROJECT))
        return str(state), int(files or 0), int(stored or 0)


async def test_a_batch_that_waits_for_an_erasure_stores_nothing(db_engine: AsyncEngine, import_id: int) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as eraser:
        await _confirm(eraser)
        batch = asyncio.create_task(_take(db_engine, import_id, 2))
        await asyncio.sleep(0.5)
        assert not batch.done()
        await eraser.commit()
        # The chat is being worked on, so the batch is refused before it looks at its import.
        with pytest.raises(AppError) as refused:
            await asyncio.wait_for(batch, timeout=30)
    assert refused.value.code == "erasure_running"
    assert await _left(db_engine, import_id) == ("cancelled", 0, 2)


async def test_an_erasure_that_waits_for_a_batch_finds_what_it_stored(db_engine: AsyncEngine, import_id: int) -> None:
    async def confirm() -> int:
        async with AsyncSession(db_engine, expire_on_commit=False) as eraser:
            await _confirm(eraser)
            seen = await eraser.scalar(select(func.count()).where(Passage.project_id == _PROJECT))
            await eraser.commit()
            return int(seen or 0)

    async with AsyncSession(db_engine, expire_on_commit=False) as importer:
        assert await history_import.take(importer, import_id, _batch(2), _ACTOR)
        waiting = asyncio.create_task(confirm())
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await importer.commit()
        assert await asyncio.wait_for(waiting, timeout=30) == 4
    assert await _left(db_engine, import_id) == ("cancelled", 0, 4)
    with pytest.raises(AppError):
        await _take(db_engine, import_id, 4)
    assert (await _left(db_engine, import_id))[2] == 4


async def test_a_batch_that_waits_while_its_chat_is_deleted_stores_nothing(
    db_engine: AsyncEngine, import_id: int
) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as purge:
        await purge.execute(text("DELETE FROM conv.conversations WHERE project_id = :p"), {"p": _PROJECT})
        batch = asyncio.create_task(_take(db_engine, import_id, 2))
        await asyncio.sleep(0.5)
        assert not batch.done()
        await purge.commit()
        with pytest.raises(AppError) as refused:
            await asyncio.wait_for(batch, timeout=30)
    assert refused.value.status_code == 404
    assert await _left(db_engine, import_id) == ("None", 0, 0)
