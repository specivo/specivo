"""Migration 0205 adds ``speech_jobs`` and ``meetings.media_original_attachment_id``.

Upgrade creates the table (with its checks and indexes) and one nullable
column of ``meetings``, so existing meetings keep their recording as it is.
Downgrade drops both and keeps the meetings.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0205_speech_jobs.py"
_CHECKS = {
    "ck_speech_jobs_kind",
    "ck_speech_jobs_status",
    "ck_speech_jobs_result",
    "ck_speech_jobs_cleanup_status",
    "ck_speech_jobs_delivery",
    "ck_speech_jobs_pending",
}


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


async def _state() -> tuple[bool, bool, set[str], set[str]]:
    """Whether the table and the meetings column exist, the table's checks and its indexes."""
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            table = await conn.scalar(text("SELECT to_regclass('public.speech_jobs') IS NOT NULL"))
            column = await conn.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns"
                    " WHERE table_name = 'meetings' AND column_name = 'media_original_attachment_id'"
                )
            )
            checks = set(
                (
                    await conn.execute(
                        text(
                            "SELECT conname FROM pg_constraint WHERE contype = 'c'"
                            " AND conrelid = to_regclass('public.speech_jobs')"
                        )
                    )
                ).scalars()
            )
            indexes = set(
                (await conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'speech_jobs'"))).scalars()
            )
            return bool(table), bool(column), checks, indexes
    finally:
        await engine.dispose()


async def test_the_migration_adds_the_speech_jobs_and_downgrades_cleanly() -> None:
    revision, down = _revisions()
    assert (revision, down) == ("0205", "0204")
    try:
        table, column, checks, indexes = await _state()
        assert table and column
        assert _CHECKS <= checks, checks
        assert {"uq_speech_jobs_client_ref", "uq_speech_jobs_open_per_kind", "ix_speech_jobs_open"} <= indexes
        _alembic("downgrade", down)
        table, column, _checks, _indexes = await _state()
        assert not table and not column
        _alembic("upgrade", revision)
        table, column, _checks, _indexes = await _state()
        assert table and column
    finally:
        _alembic("upgrade", "head")
