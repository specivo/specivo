"""Calling a tool as a reader of a leak world, and what may be in the answer: shared by the MCP leak sweeps.

Not a test module. The caller uses the ``tool_engine`` and ``use_test_session`` fixtures, so a call runs on the
test's session.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from specivo.mcp import server
from tests.integration.leak_harness import MISSING_NUMBER, LeakWorld, as_read, steady, wanted
from tests.integration.leak_mcp import McpRead
from tests.integration.leak_world import Reader
from tests.integration.mcp_meeting_world import call
from tests.integration.meeting_world import World


def keyed(readers: tuple[Reader, ...]) -> tuple[Reader, ...]:
    """Readers that can call a tool: they hold an API key (anonymous visitors have none)."""
    return tuple(r for r in readers if r.who is not None and r.api)


ToolFn = Callable[..., Awaitable[str]]


def tool(name: str) -> ToolFn:
    return server.mcp._tool_manager.get_tool(name).fn  # type: ignore[no-any-return]


async def refresh_rows(db: AsyncSession, world: World) -> None:
    """Read the world's rows again: a rollback expired them, and a fixture reads them outside a query."""
    for row in (world.project, world.other, *world.users.values(), *world.issues.values()):
        await db.refresh(row)


async def answer(
    cw: LeakWorld, db: AsyncSession, reader: Reader, fn: ToolFn, kwargs: dict[str, Any]
) -> tuple[str, bool]:
    """What *reader* gets from the tool (an error counts as the answer) and whether the call failed.

    A failed call rolls the shared session back, which expires the world's rows: they are read again.
    """
    assert reader.who is not None
    try:
        return await call(cw.world, reader.who, fn, **kwargs), False
    except ToolError as exc:
        await refresh_rows(db, cw.world)
        return str(exc), True


def _norm(text: str, number: int) -> str:
    """The text with the item's number made neutral, so two refusals compare equal."""
    return re.sub(rf"/{number}(?![0-9])", "/N", text)


def _plain(text: str) -> str:
    """The text without what is new in every answer: the moment, and the tag around what people wrote."""
    return re.sub(r"CONTENT [0-9a-f]{8}\b", "CONTENT TAG", steady(text))


@asynccontextmanager
async def _without_the_items(cw: LeakWorld, db: AsyncSession) -> AsyncIterator[None]:
    """The restricted items are gone for the block.

    A tool commits the test's session: only a savepoint of the connection, under the session, undoes the removal.
    """
    connection = db.bind
    assert isinstance(connection, AsyncConnection)
    await db.commit()
    savepoint = await connection.begin_nested()
    try:
        for change in cw.removal():
            await db.execute(change.execution_options(synchronize_session=False))
        await db.commit()
        yield
    finally:
        await db.rollback()
        await savepoint.rollback()
        db.expire_all()
        await refresh_rows(db, cw.world)


async def _like_without(cw: LeakWorld, entry: McpRead, db: AsyncSession, reader: Reader, text: str) -> list[str]:
    """What *reader*, who is outside, was told that they would not be told without the items."""
    async with _without_the_items(cw, db):
        said, _ = await answer(cw, db, reader, tool(entry.tool), entry.args(cw))
    without = as_read(said)
    if _plain(text) == _plain(without):
        return []
    return [f"[{entry.id}] {reader.name}: differs without the item: {text[:300]!r} vs {without[:300]!r}"]


async def read_problems(
    cw: LeakWorld, entry: McpRead, db: AsyncSession, readers: tuple[Reader, ...], never: tuple[str, ...]
) -> list[str]:
    """What is wrong with *entry* for *readers*: markers outside, a differing refusal, nothing for those inside."""
    problems: list[str] = []
    fn = tool(entry.tool)
    forbidden = (*(f for f in cw.forbidden if not (entry.echoes_ref and f == cw.item_ref)), *never)
    gone = dataclasses.replace(cw, number=MISSING_NUMBER)
    for reader in readers:
        if reader.named(entry.skip_readers):
            continue
        text, failed = await answer(cw, db, reader, fn, entry.args(cw))
        text = as_read(text)
        where = f"[{entry.id}] {reader.name}"
        if entry.echoes_ref and not reader.may_open:
            missing, _ = await answer(cw, db, reader, fn, entry.args(gone))
            if _norm(text, cw.number) != _norm(as_read(missing), MISSING_NUMBER):
                problems.append(f"{where}: differs from a missing item's answer: {text[:160]!r} vs {missing[:160]!r}")
        if entry.like_without and not reader.may_open and not failed:
            problems += await _like_without(cw, entry, db, reader, text)
        if any(words in text for words in never):
            problems.append(f"{where}: redacted words in the answer")
        if not reader.controls:
            continue
        if entry.absent_for_all or not reader.may_open:
            problems += [f"{where}: {s!r} in the answer" for s in forbidden if s in text]
        else:
            if failed:
                problems.append(f"{where}: refused: {text[:200]}")
            problems += [
                f"{where}: {wanted(t, cw)!r} missing from the answer (positive control)"
                for t in entry.shows
                if wanted(t, cw) not in text
            ]
    return problems
