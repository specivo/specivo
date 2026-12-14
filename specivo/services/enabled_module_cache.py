"""Which projects have a module enabled, read once per session and module.

A page that decides several module-gated permissions (the wiki for wiki pages,
concepts and typed links, meetings for passage mentions) asks the same
question about the same projects many times; each project's answer is kept in
``session.info``, so it lives exactly as long as the request's (or MCP tool
call's) session and is never shared between concurrent requests.

The cache never answers stale for this session's own changes: it is dropped
when a flush writes, changes or deletes an ``EnabledModule`` row, when a
statement that may write ``enabled_modules`` runs through ``session.execute``
(an INSERT, UPDATE or DELETE on it, a DELETE on ``projects``, which cascades to
it, or raw SQL text; a write on the raw connection, or one hidden in a
data-modifying CTE of another statement, must call ``clear_module_cache``),
when a flush deletes a project, when the session rolls
back (a savepoint included), and when it commits a transaction that did
either of those writes; it is bypassed while an ``EnabledModule`` is added,
changed or deleted but not yet flushed.

A commit that wrote no module keeps the answers, as the session's role cache
does: a request or task that commits its own unrelated work and then checks
permissions again needs no second read. Like the roles, the answers are the
session's view: a module another session switches off applies to the next
request or MCP tool call, which starts with a new session. A loop that reuses
one session for independent units of work calls ``clear_module_cache`` next to
``clear_role_cache`` between them.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, SessionTransaction
from sqlalchemy.sql.expression import Alias

from specivo.core.sql_ids import id_in
from specivo.models.project import EnabledModule, Project

_CACHE_KEY = "specivo.enabled_module_cache"
#: ``session.info`` key: set while the open transaction has written a module or run a write statement.
_WROTE_KEY = "specivo.enabled_module_cache.wrote"


def _touches_modules(objects: Iterable[Any]) -> bool:
    return any(isinstance(obj, EnabledModule) for obj in objects)


def _pending_module_change(session: AsyncSession | Session) -> bool:
    """True while an ``EnabledModule`` is added, changed or deleted in *session* and not flushed yet."""
    return _touches_modules(session.new) or _touches_modules(session.dirty) or _touches_modules(session.deleted)


async def _read(session: AsyncSession, ids: set[int], module: str) -> set[int]:
    rows = await session.execute(
        select(EnabledModule.project_id).where(id_in(EnabledModule.project_id, ids), EnabledModule.name == module)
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


def _forget_after_write(session: Session) -> None:
    clear_module_cache(session)
    session.info[_WROTE_KEY] = True


@event.listens_for(Session, "after_flush")
def _after_flush(session: Session, _flush_context: Any) -> None:
    # A deleted project takes its enabled_modules rows with it, by a database cascade.
    deleted_project = any(isinstance(obj, Project) for obj in session.deleted)
    if deleted_project or _pending_module_change(session):
        _forget_after_write(session)


def _may_write_modules(state: ORMExecuteState) -> bool:
    """True for a statement that may change ``enabled_modules``; raw SQL text always may."""
    if state.is_select:
        return False
    if not (state.is_insert or state.is_update or state.is_delete):
        return True
    target = state.statement.table  # type: ignore[attr-defined]
    table: str = (target.element if isinstance(target, Alias) else target).name  # type: ignore[union-attr]
    return table == EnabledModule.__tablename__ or (state.is_delete and table == Project.__tablename__)


@event.listens_for(Session, "do_orm_execute")
def _on_execute(state: ORMExecuteState) -> None:
    # A write statement on another table (a bulk insert of issues, say) leaves the answers alone,
    # so a commit after it does not cost the next permission check a module read.
    if _may_write_modules(state):
        _forget_after_write(state.session)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    # Only a transaction that wrote a module (or might have) starts the next one over.
    if session.info.pop(_WROTE_KEY, False):
        clear_module_cache(session)


@event.listens_for(Session, "after_soft_rollback")
def _after_soft_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    clear_module_cache(session)
    if previous_transaction.parent is None:
        # Only the end of the whole transaction forgets the mark: a rolled-back savepoint (or a
        # failed flush inside one) leaves the outer transaction's writes, and their mark, in place.
        session.info.pop(_WROTE_KEY, None)
