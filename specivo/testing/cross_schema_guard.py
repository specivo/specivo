"""Every test's SQL keeps the conversations boundary: a statement joining ``conv`` and core fails the test.

The shared ``db_engine`` fixture installs :func:`install` on each test's
engine. A ``before_cursor_execute`` listener sees every statement the test
sends through it; the few that name ``conv`` (a plain substring check, so the
rest cost nothing more) go through the boundary test's matcher
(:func:`specivo.testing.cross_schema.violation`, cached per statement text).
A statement that joins the two schemas outside the allow-list
(:mod:`specivo.conversations.cross_schema_allowlist`) is recorded, and the
fixture fails the test at teardown with the statements. The statement itself
still runs: the test sees its normal outcome first.

Opting out: the marker ``allow_cross_schema_sql`` on a test that builds such
a statement on purpose (the boundary test's own negative case), the comment
:data:`TEST_READ` in a test helper's statement (it reads a meeting's
conversation in one statement), or
``SPECIVO_CROSS_SCHEMA_GUARD=0`` for a whole local run (to measure its
cost; refused when ``CI`` is set). The comment is for ``specivo/testing``
only: a unit test fails when it appears anywhere else under ``specivo/``.
Statements sent on engines the test makes itself are not seen.
"""

from __future__ import annotations

import os
from functools import cache, lru_cache
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

#: The marker that lets one test send statements that cross the boundary.
OPT_OUT_MARKER = "allow_cross_schema_sql"
#: ``0`` turns the guard off for the run.
ENV_SWITCH = "SPECIVO_CROSS_SCHEMA_GUARD"
#: Marks a statement a test helper builds across the boundary on purpose (``factories.meeting.conversation_id_of``).
TEST_READ = "/* conv-test-read */"
_SHOWN = 400


def enabled() -> bool:
    """Whether the guard runs; switching it off is refused on CI (``CI`` set), where it must always run."""
    if os.environ.get(ENV_SWITCH, "1") != "0":
        return True
    if os.environ.get("CI", "").lower() not in ("", "0", "false"):
        raise RuntimeError(f"{ENV_SWITCH}=0 is for a local measurement only; CI runs with the guard")
    return False


@cache
def _core_tables() -> frozenset[str]:
    import specivo.models  # noqa: F401  (every core table on the metadata)
    from specivo.models.base import Base

    return frozenset(t.name for t in Base.metadata.tables.values() if t.schema is None)


@lru_cache(maxsize=8192)
def _violation(statement: str) -> str | None:
    from specivo.testing.cross_schema import violation

    return violation(statement, _core_tables())


def _names_conv(statement: str) -> bool:
    return "conv." in statement or '"conv"' in statement


def install(engine: AsyncEngine) -> list[str]:
    """Watch *engine*'s statements; the list the violations are appended to."""
    found: list[str] = []

    def _check(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if _names_conv(statement) and TEST_READ not in statement and (why := _violation(statement)) is not None:
            found.append(f"{why}:\n    {' '.join(statement.split())[:_SHOWN]}")

    event.listen(engine.sync_engine, "before_cursor_execute", _check)
    return found


def report(found: list[str]) -> str:
    """The failure message for the statements in *found*."""
    head = f"{len(found)} statement(s) joined schema conv with core outside the allow-list"
    hint = f"(see ADR 0004; mark a deliberate case with @pytest.mark.{OPT_OUT_MARKER})"
    return "\n".join([f"{head} {hint}:", *dict.fromkeys(found)])
