"""Which project a key names, resolved once per session.

A web page often resolves the key in its URL twice: once to work out the
project's sidebar for the reader (``specivo.web.deps.load_project_navigation``)
and once more in the page itself. ``ProjectService.get_by_key`` keeps each
key it resolved in ``session.info``, so the second lookup is free. Like the
module cache (``enabled_module_cache``) the answers live exactly as long as
the request's (or MCP tool call's) session and are never shared between
concurrent requests.

The cache never answers stale for this session's own changes: it is dropped
when a flush writes, changes or deletes a ``Project`` or a ``ProjectKeyAlias``
(a rename, a new project taking a retired key, a deletion), when a statement
that may write either table runs through ``session.execute`` (an INSERT,
UPDATE or DELETE on it, or raw SQL text), and when the session rolls back (a
savepoint included); it is bypassed while such an object is added, changed or
deleted but not yet flushed. Only keys that named a project are kept: a miss
is asked again. The API key's project limit is applied by the caller on every
lookup, cached or not.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, SessionTransaction

from specivo.core.session_hooks import session_hook
from specivo.models.project import Project, ProjectKeyAlias
from specivo.services.session_cache_events import pending_change, statement_may_write

_CACHE_KEY = "specivo.project_key_cache"
_TABLES = frozenset({Project.__tablename__, ProjectKeyAlias.__tablename__})


def _pending_key_change(session: AsyncSession | Session) -> bool:
    """True while a ``Project`` or ``ProjectKeyAlias`` is added, changed or deleted and not flushed yet."""
    return pending_change(session, (Project, ProjectKeyAlias))


def cached_project(session: AsyncSession, key: str) -> Project | None:
    """The project *key* named earlier in this session, or None when it was not asked (or may have changed)."""
    if _pending_key_change(session):
        return None
    cache: dict[str, Project] = session.info.get(_CACHE_KEY, {})
    project = cache.get(key.upper())
    if project is None:
        return None
    state = inspect(project)
    if not state.persistent or state.expired_attributes:
        cache.pop(key.upper(), None)
        return None
    return project


def remember_project(session: AsyncSession, key: str, project: Project) -> None:
    """Keep *project* as the answer for *key* for the rest of the session."""
    if _pending_key_change(session):
        return
    session.info.setdefault(_CACHE_KEY, {})[key.upper()] = project


def clear_project_key_cache(session: AsyncSession | Session) -> None:
    """Forget every key answer cached on *session*."""
    session.info.pop(_CACHE_KEY, None)


@session_hook("after_flush")
def _after_flush(session: Session, _flush_context: Any) -> None:
    if _pending_key_change(session):
        clear_project_key_cache(session)


@event.listens_for(Session, "do_orm_execute")
def _on_execute(state: ORMExecuteState) -> None:
    # A statement that may change a project's key or its aliases; raw SQL text always may.
    if statement_may_write(state, _TABLES):
        clear_project_key_cache(state.session)


@session_hook("after_soft_rollback")
def _after_soft_rollback(session: Session, _previous_transaction: SessionTransaction) -> None:
    clear_project_key_cache(session)
