"""One SQL statement recorder for the tests that count or inspect statements.

``recorded_statements`` listens to ``before_cursor_execute`` on the engine behind a session
and yields the list of statements run inside the ``with`` block::

    with recorded_statements(db_session) as statements:
        await service.do_work(db_session)
    assert len(statements) == 3

By default the savepoint statements are left out, whether the test harness or the code under
test opened them (``commit()`` becomes a savepoint release and restart in the harness, a request
can open one), so a count does not depend on how the test is run. Pass ``savepoints=True`` for
the rare check that wants every statement the driver saw.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

SAVEPOINT_PREFIXES = ("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")


def is_savepoint_statement(statement: str) -> bool:
    """True for the statements that open, release or roll back a savepoint."""
    return statement.lstrip()[:21].upper().startswith(SAVEPOINT_PREFIXES)


def _sync_engine(source: AsyncSession | AsyncEngine | AsyncConnection | Engine) -> Engine:
    bind = source.bind if isinstance(source, AsyncSession) else source
    if isinstance(bind, Engine):
        return bind
    if isinstance(bind, (AsyncEngine, AsyncConnection)):
        return bind.sync_engine
    raise TypeError(f"cannot record statements of {type(source).__name__}")


@contextmanager
def recorded_statements(
    source: AsyncSession | AsyncEngine | AsyncConnection | Engine, *, savepoints: bool = False
) -> Iterator[list[str]]:
    """Yield the SQL statements the engine behind *source* runs inside the block.

    *source* is the test's session, an async engine or connection, or a sync engine. The list
    fills while the block runs and stays readable after it. Statements are the raw SQL text
    (not the parameters). ``savepoints=True`` keeps ``SAVEPOINT``, ``RELEASE SAVEPOINT`` and
    ``ROLLBACK TO SAVEPOINT``.
    """
    statements: list[str] = []
    engine = _sync_engine(source)

    def _record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if savepoints or not is_savepoint_statement(statement):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _record)
