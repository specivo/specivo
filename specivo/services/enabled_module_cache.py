"""Which projects have a module enabled, read once per session and module.

A page that decides several module-gated permissions (the wiki for wiki pages,
concepts and typed links, meetings for passage mentions) asks the same
question about the same projects many times; each project's answer is kept in
``session.info``, so it lives exactly as long as the request's (or MCP tool
call's) session and is never shared between concurrent requests.

The cache never answers stale for this session's own changes: it is dropped
when a flush writes, changes or deletes an ``EnabledModule`` row, when any
statement other than a SELECT runs through ``session.execute`` (a write on
the raw connection must call ``clear_module_cache``), when the session
commits and when it rolls back (a savepoint included), and it is bypassed
while an ``EnabledModule`` is added, changed or deleted but not yet flushed.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session

from specivo.models.project import EnabledModule

_CACHE_KEY = "specivo.enabled_module_cache"


def _touches_modules(objects: Iterable[Any]) -> bool:
    return any(isinstance(obj, EnabledModule) for obj in objects)


def _pending_module_change(session: AsyncSession) -> bool:
    """True while an ``EnabledModule`` is added, changed or deleted in *session* and not flushed yet."""
    return _touches_modules(session.new) or _touches_modules(session.dirty) or _touches_modules(session.deleted)


async def _read(session: AsyncSession, ids: set[int], module: str) -> set[int]:
    rows = await session.execute(
        select(EnabledModule.project_id).where(EnabledModule.project_id.in_(ids), EnabledModule.name == module)
    )
    return set(rows.scalars())


async def projects_with_module(session: AsyncSession, project_ids: Iterable[int], module: str) -> set[int]:
    """Return the ids among *project_ids* of the projects with *module* enabled.

    One query for the projects not asked about yet in this session, none when
    all of them were.
    """
    ids = set(project_ids)
    if not ids:
        return set()
    if _pending_module_change(session):
        return await _read(session, ids, module)
    known: dict[int, bool] = session.info.setdefault(_CACHE_KEY, {}).setdefault(module, {})
    missing = ids - known.keys()
    if missing:
        enabled = await _read(session, missing, module)
        known.update({project_id: project_id in enabled for project_id in missing})
    return {project_id for project_id in ids if known[project_id]}


def clear_module_cache(session: AsyncSession | Session) -> None:
    """Forget every module answer cached on *session*."""
    session.info.pop(_CACHE_KEY, None)


@event.listens_for(Session, "after_flush")
def _after_flush(session: Session, _flush_context: Any) -> None:
    if _touches_modules(session.new) or _touches_modules(session.dirty) or _touches_modules(session.deleted):
        clear_module_cache(session)


@event.listens_for(Session, "do_orm_execute")
def _on_execute(state: ORMExecuteState) -> None:
    # Anything but a SELECT (an INSERT, UPDATE or DELETE statement, or raw SQL text) may change
    # enabled_modules; the cache is for the read path, so it is simply forgotten.
    if not state.is_select:
        clear_module_cache(state.session)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    clear_module_cache(session)


@event.listens_for(Session, "after_soft_rollback")
def _after_soft_rollback(session: Session, _previous_transaction: Any) -> None:
    clear_module_cache(session)
