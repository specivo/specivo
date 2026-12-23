"""Migration 0202 adds ``meeting_proposals`` and the summary provenance columns of ``meetings``.

Upgrade creates the table (with its checks and indexes) and adds four
nullable columns to ``meetings``, so existing meetings keep their summary
with no provenance. Downgrade drops both and keeps the meetings.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0202_meeting_proposals.py"
_SUMMARY_COLUMNS = {"summary_origin", "summary_by_id", "summary_on_behalf_of_id", "summary_confirmed_by_id"}


def _revisions() -> tuple[str, str]:
    source = _MIGRATION.read_text(encoding="utf-8")
    revision = re.search(r'^revision = "([^"]+)"', source, re.M)
    down = re.search(r'^down_revision = "([^"]+)"', source, re.M)
    assert revision and down
    return revision.group(1), down.group(1)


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


async def _state() -> tuple[bool, set[str], set[str]]:
    """Whether the table exists, the summary columns of ``meetings``, the table's check constraints."""
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            table = await conn.scalar(text("SELECT to_regclass('public.meeting_proposals') IS NOT NULL"))
            columns = set(
                (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns"
                            " WHERE table_name = 'meetings' AND column_name LIKE 'summary_%'"
                        )
                    )
                ).scalars()
            )
            checks = set(
                (
                    await conn.execute(
                        text(
                            "SELECT conname FROM pg_constraint WHERE contype = 'c'"
                            " AND conrelid = to_regclass('public.meeting_proposals')"
                        )
                    )
                ).scalars()
            )
            return bool(table), columns, checks
    finally:
        await engine.dispose()


async def test_the_migration_adds_the_proposals_and_the_summary_provenance_and_downgrades_cleanly() -> None:
    revision, down = _revisions()
    assert (revision, down) == ("0202", "0201")
    try:
        table, columns, checks = await _state()
        assert table and columns == _SUMMARY_COLUMNS
        assert {"ck_meeting_proposals_kind", "ck_meeting_proposals_status"} <= checks, checks
        _alembic("downgrade", down)
        table, columns, _checks = await _state()
        assert not table and not columns
        _alembic("upgrade", revision)
        table, columns, _checks = await _state()
        assert table and columns == _SUMMARY_COLUMNS
    finally:
        _alembic("upgrade", "head")
