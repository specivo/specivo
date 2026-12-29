"""Erasure requests and accounts as the administration lists them; the caller has checked for an administrator."""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.erasure import ErasureRequest
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.source import Source
from specivo.core.sql_ids import id_in
from specivo.core.sql_like import containing


async def page(session: AsyncSession, offset: int, limit: int) -> tuple[list[ErasureRequest], int]:
    """The requests, the newest first, and how many there are."""
    total = int(await session.scalar(select(func.count()).select_from(ErasureRequest)) or 0)
    rows = await session.scalars(select(ErasureRequest).order_by(ErasureRequest.id.desc()).offset(offset).limit(limit))
    return list(rows), total


async def search_accounts(
    session: AsyncSession, q: str, offset: int, limit: int
) -> tuple[list[tuple[ChatIdentity, str]], int]:
    """Accounts whose name, user name or id at the source holds *q*, each with its source's name, and how many."""
    pattern = containing(q)
    columns = (ChatIdentity.display_name, ChatIdentity.username, ChatIdentity.external_user_id)
    matching = or_(*(column.ilike(pattern, escape="\\") for column in columns))
    total = int(await session.scalar(select(func.count()).select_from(ChatIdentity).where(matching)) or 0)
    rows = await session.execute(
        select(ChatIdentity, Source.name)
        .join(Source, Source.id == ChatIdentity.source_id)
        .where(matching)
        .order_by(func.lower(func.coalesce(ChatIdentity.display_name, ChatIdentity.username)), ChatIdentity.id)
        .offset(offset)
        .limit(limit)
    )
    return list(rows.tuples()), total


async def accounts_by_ids(session: AsyncSession, ids: Collection[int]) -> dict[int, tuple[ChatIdentity, str]]:
    """The accounts with these ids, each with the name of its source."""
    rows = await session.execute(
        select(ChatIdentity, Source.name)
        .join(Source, Source.id == ChatIdentity.source_id)
        .where(id_in(ChatIdentity.id, ids))
    )
    return {account.id: (account, source) for account, source in rows.tuples()}
