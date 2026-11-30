"""Agent sessions read model: a rebuild's candidate read stays linear in what it reads.

The one statement that finds the windows a client session may be matched to
by marks also returns the session tree (every main row that explains a mark,
and their ancestors) as one JSON value. Sent on every evidence row, it was
decoded once per row: rows times tree entries, which grew one inline rebuild
of a busy account to hundreds of MB in the API process. The tree now comes
on one row only, and the evidence comes without duplicates (each usage entry
and activity row of a session near one instant gave the same evidence again).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_session import AgentSession
from specivo.services.agent_work_session_service import AgentWorkSessionService
from tests.services.test_agent_work_session_matching import (  # noqa: F401 - the world fixture
    PARENT,
    World,
    _activity,
    _connections,
    _entry,
    _mark,
    _window,
    world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = AgentWorkSessionService()
CHILDREN = [f"awr-child-{n}" for n in range(6)]
WINDOWS = 4


@contextmanager
def _candidate_rows(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[Any]]]:
    """Record the rows of every candidate read (the statement with the ``below`` CTE) the session runs."""
    seen: list[list[Any]] = []
    execute = db.execute

    async def recording(statement: Any, *args: Any, **kwargs: Any) -> Result[Any]:
        result = await execute(statement, *args, **kwargs)
        # Tied to the name of the candidate read's recursive CTE (``below``).
        if "below(external" not in str(statement):
            return result
        frozen = result.freeze()
        seen.append(list(frozen.data))
        return frozen()

    monkeypatch.setattr(db, "execute", recording)
    yield seen


async def _busy_tree(db: AsyncSession, w: World) -> list[AgentSession]:
    """A parent session and six children working on one issue around the windows' marks.

    Every child explains every mark (two usage entries and an activity row each, so the evidence
    repeats), and the tree has the parent and the six children.
    """
    await _entry(db, w, w.issues[0], session_id=PARENT, start=0, end=900)
    for child in CHILDREN:
        await _entry(db, w, w.issues[0], session_id=child, start=0, end=450, parent=PARENT)
        late = await _entry(db, w, w.issues[0], session_id=child, start=300, end=900, parent=PARENT)
        await _activity(db, late, [(0, 60), (290, 330)])
    windows = [await _window(db, w, f"awr-conn-{n}") for n in range(WINDOWS)]
    for window in windows:
        await _mark(db, window, w.issues[0], 5)
    # The parent's row first: a child does not take a window from a parent without one.
    await _svc.rebuild(db, w.agent.id, PARENT)
    for child in CHILDREN:
        await _svc.rebuild(db, w.agent.id, child)
    return windows


async def test_the_candidate_read_sends_the_tree_once_and_no_evidence_twice(
    db_session: AsyncSession,
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _busy_tree(db_session, world)

    with _candidate_rows(db_session, monkeypatch) as reads:
        await _svc.rebuild(db_session, world.agent.id, PARENT)

    assert len(reads) == 1
    rows = reads[0]
    # The windows' marks are explained by the seven sessions of the tree: many evidence rows.
    assert len(rows) >= WINDOWS * (1 + len(CHILDREN))
    trees = [row.tree for row in rows if row.tree is not None]
    assert len(trees) == 1
    assert {entry[0] for entry in trees[0]} >= {PARENT, *CHILDREN}
    # Each window's stored matches come once, like the tree.
    stored_rows = [row.id for row in rows if row.stored is not None]
    assert len(stored_rows) == len(set(stored_rows))
    evidence = [(row.id, row.issue_id, row.at, row.external_session_id, row.tool_slug) for row in rows]
    assert len(evidence) == len(set(evidence))


async def test_the_match_is_unchanged_by_the_lighter_read(
    db_session: AsyncSession,
    world: World,  # noqa: F811
) -> None:
    """Every window's marks are explained by sessions of one tree only: each window goes to the parent."""
    windows = await _busy_tree(db_session, world)

    await _svc.rebuild(db_session, world.agent.id, PARENT)

    for window in windows:
        assert await _connections(db_session, window) == {(PARENT, "marks", 1)}
