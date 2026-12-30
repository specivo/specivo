"""Which projects have a module enabled, read once per session and project.

A page that decides several module-gated permissions (the wiki for wiki pages,
concepts and typed links, meetings for passage mentions and the sidebar) asks
the same question about the same projects many times. The first question
about a project reads all of its enabled modules in one query, so a later
question about another module of the same project costs nothing; each
project's module names are kept in ``session.info``, so they live exactly as
long as the request's (or MCP tool call's) session and are never shared
between concurrent requests.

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

from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, ORMExecuteState, Session, SessionTransaction
from sqlalchemy.sql.selectable import ScalarSelect

from specivo.core.session_hooks import session_hook
from specivo.core.sql_ids import id_in
from specivo.models.project import EnabledModule, Project
from specivo.services.session_cache_events import pending_change, statement_may_write, statement_target

_CACHE_KEY = "specivo.enabled_module_cache"
#: ``session.info`` key: set while the open transaction has written a module or run a write statement.
_WROTE_KEY = "specivo.enabled_module_cache.wrote"


def _pending_module_change(session: AsyncSession | Session) -> bool:
    """True while an ``EnabledModule`` is added, changed or deleted in *session* and not flushed yet."""
    return pending_change(session, (EnabledModule,))


async def _read(session: AsyncSession, ids: set[int]) -> dict[int, frozenset[str]]:
    """Every enabled module of the projects *ids*, by project id (an empty set for a project with none)."""
    rows = await session.execute(
        select(EnabledModule.project_id, EnabledModule.name).where(id_in(EnabledModule.project_id, ids))
    )
    names: dict[int, set[str]] = {project_id: set() for project_id in ids}
    for project_id, name in rows:
        names[project_id].add(name)
    return {project_id: frozenset(enabled) for project_id, enabled in names.items()}


async def projects_with_module(session: AsyncSession, project_ids: Iterable[int], module: str) -> set[int]:
    """Return the ids among *project_ids* of the projects with *module* enabled.

    One query for the projects not asked about yet in this session (whatever
    the module), none when all of them were.
    """
    ids = set(project_ids)
    if not ids:
        return set()
    if _pending_module_change(session):
        fresh = await _read(session, ids)
        return {project_id for project_id in ids if module in fresh[project_id]}
    known: dict[int, frozenset[str]] = session.info.setdefault(_CACHE_KEY, {})
    missing = ids - known.keys()
    if missing:
        known.update(await _read(session, missing))
    return {project_id for project_id in ids if module in known[project_id]}


async def enabled_modules(session: AsyncSession, project_id: int) -> frozenset[str]:
    """The names of every module enabled in the project; the same one query as :func:`projects_with_module`."""
    if _pending_module_change(session):
        return (await _read(session, {project_id}))[project_id]
    known: dict[int, frozenset[str]] = session.info.setdefault(_CACHE_KEY, {})
    if project_id not in known:
        known.update(await _read(session, {project_id}))
    return known[project_id]


def enabled_modules_column() -> ScalarSelect[Any]:
    """A column of a project query: the names of the project's enabled modules, as an array (NULL with none).

    A query that loads a project anyway adds it and hands the answer to
    :func:`remember_modules`, so the session's first module question about
    that project costs no query of its own.
    """
    return modules_of(Project.id)


def modules_of(project_id: InstrumentedAttribute[int]) -> ScalarSelect[Any]:
    """:func:`enabled_modules_column` for a query that has only a column with the project's id."""
    return (
        select(func.array_agg(EnabledModule.name))
        .where(EnabledModule.project_id == project_id)
        .correlate(project_id.class_)
        .scalar_subquery()
    )


def remember_modules(session: AsyncSession, project_id: int, names: Iterable[str] | None) -> None:
    """Keep *names* as the project's enabled modules for the rest of the session (unless a change is pending)."""
    if _pending_module_change(session):
        return
    session.info.setdefault(_CACHE_KEY, {})[project_id] = frozenset(names or ())


def clear_module_cache(session: AsyncSession | Session) -> None:
    """Forget every module answer cached on *session*."""
    session.info.pop(_CACHE_KEY, None)


def _forget_after_write(session: Session) -> None:
    clear_module_cache(session)
    session.info[_WROTE_KEY] = True


@session_hook("after_flush")
def _after_flush(session: Session, _flush_context: Any) -> None:
    # A deleted project takes its enabled_modules rows with it, by a database cascade.
    deleted_project = any(isinstance(obj, Project) for obj in session.deleted)
    if deleted_project or _pending_module_change(session):
        _forget_after_write(session)


def _may_write_modules(state: ORMExecuteState) -> bool:
    """True for a statement that may change ``enabled_modules``; raw SQL text always may."""
    if statement_may_write(state, frozenset({EnabledModule.__tablename__})):
        return True
    return state.is_delete and statement_target(state) == Project.__tablename__


@event.listens_for(Session, "do_orm_execute")
def _on_execute(state: ORMExecuteState) -> None:
    # A write statement on another table (a bulk insert of issues, say) leaves the answers alone,
    # so a commit after it does not cost the next permission check a module read.
    if _may_write_modules(state):
        _forget_after_write(state.session)


@session_hook("after_commit")
def _after_commit(session: Session) -> None:
    # Only a transaction that wrote a module (or might have) starts the next one over.
    if session.info.pop(_WROTE_KEY, False):
        clear_module_cache(session)


@session_hook("after_soft_rollback")
def _after_soft_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    clear_module_cache(session)
    if previous_transaction.parent is None:
        # Only the end of the whole transaction forgets the mark: a rolled-back savepoint (or a
        # failed flush inside one) leaves the outer transaction's writes, and their mark, in place.
        session.info.pop(_WROTE_KEY, None)
