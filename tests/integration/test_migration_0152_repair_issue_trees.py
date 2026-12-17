"""Migration 0152: issue trees damaged by the old move to the top level are rebuilt from ``parent_id``.

Seeded at 0151 with the rows the old move left behind (tree A after moving
A1 to the top level: A2 and its child slid into A1's old range and left tree
A with it), a healthy tree C and a parent loop (L1 and L2). The upgrade puts
A2 back under A in its sibling order, leaves C and the loop as they were,
and changes no ``updated_at`` or ``lock_version``. Downgrading and upgrading
again writes nothing.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "MTRE"
_NAME = "Migration 0152"
_LOGIN = "migration_0152_author"
_STAMP = datetime(2026, 1, 5, 9, 30, tzinfo=UTC)

#: name: (parent, root, lft, rgt) as the old move left them; None root = itself.
_SEED = {
    "A": (None, None, 1, 8),
    "A1": (None, None, 1, 4),
    "A1a": ("A1", "A1", 2, 3),
    "A2": ("A", "A1", 1, 4),
    "A2a": ("A2", "A1", 2, 3),
    "A3": ("A", "A", 6, 7),
    "C": (None, None, 1, 4),
    "C1": ("C", "C", 2, 3),
    "L1": (None, None, 1, 4),
    "L2": ("L1", "L1", 2, 3),
}
_REPAIRED = {
    "A": (None, "A", 1, 8),
    "A2": ("A", "A", 2, 5),
    "A2a": ("A2", "A", 3, 4),
    "A3": ("A", "A", 6, 7),
    "A1": (None, "A1", 1, 4),
    "A1a": ("A1", "A1", 2, 3),
    "C": (None, "C", 1, 4),
    "C1": ("C", "C", 2, 3),
    "L1": ("L2", "L1", 1, 4),
    "L2": ("L1", "L1", 2, 3),
}


def _alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _execute(sql: str, **params) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _seed() -> dict[str, int]:
    await _execute(
        "INSERT INTO projects (name, key, identifier, path, status, is_public, settings, issue_sequence) "
        "VALUES ('Tree repair', :key, 'mtre', 'mtre', 1, false, '{}', 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'mtre@example.com', 'T')", login=_LOGIN
    )
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"INSERT INTO {table} (name) VALUES (:name)", name=_NAME)
    ids: dict[str, int] = {}
    for n, (name, (_parent, _root, lft, rgt)) in enumerate(_SEED.items(), start=1):
        [(ids[name],)] = await _execute(
            "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
            " author_id, subject, lock_version, lft, rgt, updated_at)"
            " SELECT p.id, p.key, :n, t.id, s.id, pr.id, u.id, :subject, 3, :lft, :rgt, :stamp"
            " FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u"
            " WHERE p.key = :key AND t.name = :name AND s.name = :name AND pr.name = :name AND u.login = :login"
            " RETURNING id",
            n=n,
            subject=name,
            lft=lft,
            rgt=rgt,
            stamp=_STAMP,
            key=_KEY,
            name=_NAME,
            login=_LOGIN,
        )
    for name, (parent, root, _lft, _rgt) in _SEED.items():
        await _execute(
            "UPDATE issues SET parent_id = :parent, root_id = :root, updated_at = :stamp WHERE id = :id",
            parent=ids[parent] if parent else None,
            root=ids[root or name],
            stamp=_STAMP,
            id=ids[name],
        )
    # The loop: L1's parent is L2, L2's parent is L1.
    await _execute(
        "UPDATE issues SET parent_id = :l2, updated_at = :stamp WHERE id = :l1",
        l1=ids["L1"],
        l2=ids["L2"],
        stamp=_STAMP,
    )
    return ids


async def _rows() -> dict[int, tuple]:
    rows = await _execute(
        "SELECT i.id, i.parent_id, i.root_id, i.lft, i.rgt, i.updated_at, i.lock_version"
        " FROM issues i JOIN projects p ON p.id = i.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: tuple(row[1:]) for row in rows}


async def test_upgrade_rebuilds_the_damaged_trees_only() -> None:
    await _cleanup()
    _alembic("downgrade", "0151")
    try:
        ids = await _seed()
        seeded = await _rows()
        _alembic("upgrade", "head")
        repaired = await _rows()

        expected = {
            ids[name]: (ids[parent] if parent else None, ids[root], lft, rgt)
            for name, (parent, root, lft, rgt) in _REPAIRED.items()
        }
        assert {issue_id: row[:4] for issue_id, row in repaired.items()} == expected
        assert {i: r[4:] for i, r in repaired.items()} == {i: r[4:] for i, r in seeded.items()}

        _alembic("downgrade", "0151")
        _alembic("upgrade", "head")
        assert await _rows() == repaired
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


async def test_the_frozen_statements_match_the_service() -> None:
    import importlib.util

    from specivo.services import issue_tree_repair

    spec = importlib.util.spec_from_file_location(
        "migration_0152", _REPO_ROOT / "alembic/versions/0152_repair_issue_trees.py"
    )
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration._CHECK == issue_tree_repair.CHECK_SQL
    assert migration._UNROOTED == issue_tree_repair.UNROOTED_SEEDS_SQL
    assert migration._REBUILD == issue_tree_repair.REBUILD_SEEDS_SQL
