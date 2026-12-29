"""Read-your-writes markers shared by web, REST and MCP callers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from math import ceil
from time import monotonic

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.db_settings import get_database_settings
from specivo.core.redis import REDIS_ERRORS, get_redis
from specivo.core.session_hooks import session_hook

_WATCH = "specivo.replica.watch"
# Keep the process on the primary for a full TTL if a marker cannot be
# written, including when Redis starts answering again during that interval.
_primary_until = 0.0


@dataclass
class CommittedWrites:
    committed: bool = False


def _mark_committed(writes: list[CommittedWrites]) -> None:
    for marker in writes:
        marker.committed = True


_writes = AfterCommitQueue("specivo.replica.writes", _mark_committed)


@contextmanager
def watch_writes(session: AsyncSession) -> Iterator[CommittedWrites]:
    marker = CommittedWrites()
    session.info[_WATCH] = marker
    try:
        yield marker
    finally:
        session.info.pop(_WATCH, None)


def has_application_writes(session: AsyncSession) -> bool:
    """Keep a read inside a request that has written on its original session."""
    marker = session.info.get(_WATCH)
    return bool(
        session.new or session.dirty or session.deleted or _writes.pending(session) or (marker and marker.committed)
    )


@contextmanager
def ignore_bookkeeping(session: AsyncSession) -> Iterator[None]:
    """Authentication metadata does not turn a read into an application write."""
    marker = session.info.pop(_WATCH, None)
    try:
        yield
    finally:
        if marker is not None:
            session.info[_WATCH] = marker


def _note_write(session: Session) -> None:
    if (marker := session.info.get(_WATCH)) is not None:
        _writes.append(session, marker)


@session_hook("after_flush")
def _flushed(session: Session, _flush_context: object) -> None:
    _note_write(session)


@event.listens_for(Session, "do_orm_execute")
def _executed(statement: ORMExecuteState) -> None:
    if _WATCH in statement.session.info and (statement.is_insert or statement.is_update or statement.is_delete):
        _note_write(statement.session)


def api_key_pin(api_key_id: int) -> str:
    return f"specivo:replica:sticky:key:{api_key_id}"


def user_pin(user_id: int) -> str:
    return f"specivo:replica:sticky:user:{user_id}"


async def pinned(*keys: str) -> bool:
    if monotonic() < _primary_until:
        return True
    try:
        return bool(await (await get_redis()).exists(*keys))
    except REDIS_ERRORS:
        return True


async def pin(*keys: str) -> None:
    global _primary_until
    settings = get_database_settings()
    seconds = ceil(max(settings.replica_sticky_seconds, settings.replica_max_lag_seconds))
    try:
        redis = await get_redis()
        if len(keys) == 1:
            await redis.set(keys[0], "1", ex=seconds)
            return
        async with redis.pipeline() as pipe:
            for key in keys:
                pipe.set(key, "1", ex=seconds)
            await pipe.execute()
    except REDIS_ERRORS:
        _primary_until = monotonic() + seconds
