"""What the per-session caches (``enabled_module_cache``, ``project_key_cache``) watch to stay fresh.

Each cache keeps answers in ``session.info`` and drops them when the session
itself may have changed the rows behind them: an object of a watched model
added, changed or deleted (pending, or in the flush that writes it), or a
statement through ``session.execute`` that may write a watched table.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session
from sqlalchemy.sql.expression import Alias


def pending_change(session: AsyncSession | Session, models: tuple[type, ...]) -> bool:
    """True while an object of one of *models* is added, changed or deleted in *session* and not flushed yet.

    In an ``after_flush`` listener, the objects the flush just wrote.
    """
    return any(_touches(objects, models) for objects in (session.new, session.dirty, session.deleted))


def _touches(objects: Iterable[Any], models: tuple[type, ...]) -> bool:
    return any(isinstance(obj, models) for obj in objects)


def statement_target(state: ORMExecuteState) -> str:
    """The table an INSERT, UPDATE or DELETE statement writes."""
    target = state.statement.table  # type: ignore[attr-defined]
    return str((target.element if isinstance(target, Alias) else target).name)  # type: ignore[union-attr]


def statement_may_write(state: ORMExecuteState, tables: frozenset[str]) -> bool:
    """True for a statement that may write one of *tables*; raw SQL text (or any other non-select) always may."""
    if state.is_select:
        return False
    if not (state.is_insert or state.is_update or state.is_delete):
        return True
    return statement_target(state) in tables
