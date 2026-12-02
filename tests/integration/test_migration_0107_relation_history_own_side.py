"""Migration 0107 swaps inverted relation history back for relations that still exist, and round-trips.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way. Rows it inserts are committed for real
(Alembic runs on its own connection) and deleted at the end.

Each relation or history entry gets its own timestamp, as each was written in
its own transaction: the migration ties an entry to a relation by
``journals.created_at = issue_relations.created_at``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "RHMIG"
_OLD_KEY = "RHOLD"
_NAME = "Migration 0107"
_LOGIN = "rhmig_author"
_T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)

#: (canonical, reversed) relation types.
_PAIRS = [("precedes", "follows"), ("blocks", "blocked"), ("duplicates", "duplicated"), ("copied_to", "copied_from")]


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


class _Seed:
    """Writes issues, relations and history entries of one test project, with explicit timestamps."""

    def __init__(self) -> None:
        self.tick = 0
        self.issues = 0
        self.sequence: dict[int, int] = {}

    def at(self) -> datetime:
        self.tick += 1
        return _T0 + timedelta(minutes=self.tick)

    async def base(self) -> None:
        await _execute(
            "INSERT INTO projects (name, key, identifier, path, status, is_public, settings, issue_sequence) "
            "VALUES ('Relation history', :key, 'rhmig', 'rhmig', 1, false, '{}', 0)",
            key=_KEY,
        )
        await _execute(
            "INSERT INTO users (login, email, display_name) VALUES (:login, 'rhmig@example.com', 'R')", login=_LOGIN
        )
        for table in ("trackers", "issue_statuses", "issue_priorities"):
            await _execute(f"INSERT INTO {table} (name) VALUES (:name)", name=_NAME)

    async def issue(self) -> tuple[int, str]:
        self.issues += 1
        rows = await _execute(
            "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id, "
            "author_id, subject, lock_version) "
            "SELECT p.id, p.key, :n, t.id, s.id, pr.id, u.id, 'Harbour task', 0 "
            "FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u "
            "WHERE p.key = :key AND t.name = :name AND s.name = :name AND pr.name = :name AND u.login = :login "
            "RETURNING id",
            n=self.issues,
            key=_KEY,
            name=_NAME,
            login=_LOGIN,
        )
        return rows[0][0], f"{_KEY}-{self.issues}"

    async def relation(self, from_id: int, to_id: int, relation_type: str, at: datetime) -> None:
        await _execute(
            "INSERT INTO issue_relations (issue_from_id, issue_to_id, relation_type, origin, created_at, updated_at) "
            "VALUES (:f, :t, :type, 'person', :at, :at)",
            f=from_id,
            t=to_id,
            type=relation_type,
            at=at,
        )

    async def entry(self, issue_id: int, prop_key: str, other_key: str, at: datetime, *, added: bool = True) -> None:
        """One history entry on *issue_id*: relation *prop_key* to *other_key* added (or removed) at *at*."""
        self.sequence[issue_id] = self.sequence.get(issue_id, 0) + 1
        rows = await _execute(
            "INSERT INTO journals (issue_id, project_id, user_id, sequence, created_at, updated_at) "
            "SELECT :issue, p.id, u.id, :seq, :at, :at FROM projects p, users u "
            "WHERE p.key = :key AND u.login = :login RETURNING id",
            issue=issue_id,
            seq=self.sequence[issue_id],
            at=at,
            key=_KEY,
            login=_LOGIN,
        )
        await _execute(
            "INSERT INTO journal_details (journal_id, property, prop_key, old_value, new_value) "
            "VALUES (:j, 'relation', :prop, :old, :new)",
            j=rows[0][0],
            prop=prop_key,
            old=None if added else other_key,
            new=other_key if added else None,
        )

    async def pair(self, a: tuple[int, str], b: tuple[int, str], a_says: str, b_says: str, at: datetime) -> None:
        await self.entry(a[0], a_says, b[1], at)
        await self.entry(b[0], b_says, a[1], at)


async def _history() -> list:
    """Every journal detail of the test project: (issue key, prop_key, old, new, property, id), by id."""
    rows = await _execute(
        "SELECT i.project_key || '-' || i.sequence_number, d.prop_key, d.old_value, d.new_value, d.property, d.id "
        "FROM journal_details d JOIN journals j ON j.id = d.journal_id JOIN issues i ON i.id = j.issue_id "
        "WHERE i.project_key = :key ORDER BY d.id",
        key=_KEY,
    )
    return rows


async def _seed() -> list[tuple[str, str, str]]:
    """Seed every case; return the entries the upgrade must change, as (issue key, before, after)."""
    s = _Seed()
    await s.base()
    expected: list[tuple[str, str, str]] = []

    for canonical, reversed_ in _PAIRS:
        # Buggy pair on a relation that still exists: "X <reversed> Y" stored as Y <canonical> X.
        x, y = await s.issue(), await s.issue()
        at = s.at()
        await s.relation(y[0], x[0], canonical, at)
        await s.pair(y, x, reversed_, canonical, at)
        expected += [(y[1], reversed_, canonical), (x[1], canonical, reversed_)]

        # Correct pair on a relation that still exists (written after the fix, or given canonically).
        x, y = await s.issue(), await s.issue()
        at = s.at()
        await s.relation(y[0], x[0], canonical, at)
        await s.pair(y, x, canonical, reversed_, at)

        # A buggy-looking pair of a deleted relation, with its "removed" entries: left alone.
        x, y = await s.issue(), await s.issue()
        await s.pair(y, x, reversed_, canonical, s.at())
        removed_at = s.at()
        await s.entry(y[0], canonical, x[1], removed_at, added=False)
        await s.entry(x[0], reversed_, y[1], removed_at, added=False)

        # Deleted and re-created: the old buggy pair stays, the new correct pair stays.
        x, y = await s.issue(), await s.issue()
        await s.pair(y, x, reversed_, canonical, s.at())
        removed_at = s.at()
        await s.entry(y[0], canonical, x[1], removed_at, added=False)
        await s.entry(x[0], reversed_, y[1], removed_at, added=False)
        at = s.at()
        await s.relation(y[0], x[0], canonical, at)
        await s.pair(y, x, canonical, reversed_, at)

    # A correct "duplicated" entry from an earlier relation the other way round (X duplicates Y,
    # since deleted), next to a buggy pair of the current Y duplicates X: only the current one changes.
    x, y = await s.issue(), await s.issue()
    await s.pair(x, y, "duplicates", "duplicated", s.at())
    at = s.at()
    await s.relation(y[0], x[0], "duplicates", at)
    await s.pair(y, x, "duplicated", "duplicates", at)
    expected += [(y[1], "duplicated", "duplicates"), (x[1], "duplicates", "duplicated")]

    # Twins: both directions of "duplicates" stored in one transaction. Ambiguous, left alone.
    x, y = await s.issue(), await s.issue()
    at = s.at()
    await s.relation(x[0], y[0], "duplicates", at)
    await s.relation(y[0], x[0], "duplicates", at)
    await s.pair(x, y, "duplicates", "duplicated", at)
    await s.pair(y, x, "duplicated", "duplicates", at)

    # Twins made in one transaction, one deleted since: two candidate entries per side, left alone.
    x, y = await s.issue(), await s.issue()
    at = s.at()
    await s.relation(y[0], x[0], "duplicates", at)
    await s.pair(x, y, "duplicates", "duplicated", at)
    await s.pair(y, x, "duplicated", "duplicates", at)

    # "X follows Y" and "X follows Z" in one transaction: each entry goes with its own relation.
    x, y, z = await s.issue(), await s.issue(), await s.issue()
    at = s.at()
    await s.relation(y[0], x[0], "precedes", at)
    await s.relation(z[0], x[0], "precedes", at)
    await s.pair(y, x, "follows", "precedes", at)
    await s.pair(z, x, "follows", "precedes", at)
    expected += [(y[1], "follows", "precedes"), (z[1], "follows", "precedes")]
    expected += [(x[1], "precedes", "follows"), (x[1], "precedes", "follows")]

    # The other issue's key changed since: moved (issue alias) and project renamed (project alias).
    x, y = await s.issue(), await s.issue()
    await _execute(
        "INSERT INTO issue_ref_aliases (old_project_key, old_sequence_number, issue_id) VALUES ('RHMOVE', 7, :id)",
        id=x[0],
    )
    at = s.at()
    await s.relation(y[0], x[0], "precedes", at)
    await s.entry(y[0], "follows", "RHMOVE-7", at)
    await s.entry(x[0], "precedes", y[1], at)
    expected += [(y[1], "follows", "precedes"), (x[1], "precedes", "follows")]

    x, y = await s.issue(), await s.issue()
    await _execute(
        "INSERT INTO project_key_aliases (old_key, project_id, renamed_by_id) "
        "SELECT :old, p.id, u.id FROM projects p, users u WHERE p.key = :key AND u.login = :login",
        old=_OLD_KEY,
        key=_KEY,
        login=_LOGIN,
    )
    at = s.at()
    await s.relation(y[0], x[0], "blocks", at)
    await s.entry(y[0], "blocked", x[1].replace(_KEY, _OLD_KEY), at)
    await s.entry(x[0], "blocks", y[1].replace(_KEY, _OLD_KEY), at)
    expected += [(y[1], "blocked", "blocks"), (x[1], "blocks", "blocked")]

    # The entry names a different issue than the relation's: not this relation's entry, left alone.
    x, y, z = await s.issue(), await s.issue(), await s.issue()
    at = s.at()
    await s.relation(y[0], x[0], "blocks", at)
    await s.entry(y[0], "blocked", z[1], at)

    # A relation entry written at another time than the relation: left alone.
    x, y = await s.issue(), await s.issue()
    await s.relation(y[0], x[0], "precedes", s.at())
    await s.pair(y, x, "follows", "precedes", s.at())

    # "relates" is symmetric and never inverted.
    x, y = await s.issue(), await s.issue()
    at = s.at()
    await s.relation(x[0], y[0], "relates", at)
    await s.pair(x, y, "relates", "relates", at)
    return expected


async def test_swaps_only_the_inverted_entries_of_existing_relations_and_round_trips() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0106")
        expected = await _seed()
        before = await _history()

        _alembic("upgrade", "0107")
        after = await _history()
        changed = [(b[0], b[1], a[1]) for b, a in zip(before, after, strict=True) if b != a]
        assert sorted(changed) == sorted(expected)
        # Only prop_key changed, and only on relation details.
        assert [(b[0], b[2], b[3], b[4], b[5]) for b in before] == [(a[0], a[2], a[3], a[4], a[5]) for a in after]
        recorded = await _execute("SELECT count(*) FROM relation_history_fix_0107")
        assert recorded == [(len(expected),)]

        _alembic("upgrade", "head")  # nothing after 0107 may touch the entries
        _alembic("downgrade", "0106")
        assert await _history() == before
        tables = await _execute("SELECT to_regclass('relation_history_fix_0107') IS NULL")
        assert tables == [(True,)]

        _alembic("upgrade", "0107")
        assert await _history() == after
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
