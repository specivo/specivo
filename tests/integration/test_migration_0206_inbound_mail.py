"""Migration 0206 adds ``mail_sources`` and ``inbound_messages``.

Upgrade creates both tables with their checks and indexes and changes no
existing row. Downgrade drops them; upgrading again gives them back.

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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0206_inbound_mail.py"
_CHECKS = {
    "ck_inbound_messages_status",
    "ck_inbound_messages_classification",
    "ck_inbound_messages_reason",
    "ck_inbound_messages_handler",
    "ck_inbound_messages_trust_level",
    "ck_inbound_messages_attempts",
    "ck_inbound_messages_raw_size",
}
_INDEXES = {
    "uq_inbound_messages_message_id_hash",
    "ix_inbound_messages_received_at",
    "ix_inbound_messages_unfinished",
    "ix_inbound_messages_raw_kept",
    "ix_inbound_messages_journal_id",
    "ix_inbound_messages_raw_sha256",
}
_SOURCE_OBJECTS = {"ck_mail_sources_kind", "uq_mail_sources_token", "ix_mail_sources_created_by_id"}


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


async def _state() -> tuple[set[str], set[str], set[str]]:
    """The tables present, the message log's checks and its indexes."""
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            tables = set(
                (
                    await conn.execute(
                        text(
                            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                            " AND tablename IN ('mail_sources', 'inbound_messages')"
                        )
                    )
                ).scalars()
            )
            checks = set(
                (
                    await conn.execute(
                        text(
                            "SELECT conname FROM pg_constraint WHERE contype = 'c'"
                            " AND conrelid = to_regclass('public.inbound_messages')"
                        )
                    )
                ).scalars()
            )
            indexes = set(
                (
                    await conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'inbound_messages'"))
                ).scalars()
            )
            source_objects = set(
                (
                    await conn.execute(
                        text(
                            "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass('public.mail_sources')"
                            " UNION SELECT indexname FROM pg_indexes WHERE tablename = 'mail_sources'"
                        )
                    )
                ).scalars()
            )
            return tables, checks, indexes | source_objects
    finally:
        await engine.dispose()


async def _insert_rejected_reason(reason: str) -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            try:
                await conn.execute(
                    text(
                        "INSERT INTO inbound_messages (message_id_hash, raw_sha256, raw_size, status, reason)"
                        " VALUES (:h, :h, 0, 'rejected', :reason)"
                    ),
                    {"h": "e" * 64, "reason": reason},
                )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def test_the_migration_adds_the_inbound_mail_tables_and_downgrades_cleanly() -> None:
    revision, down = _revisions()
    assert (revision, down) == ("0206", "0205")
    try:
        tables, checks, indexes = await _state()
        assert tables == {"mail_sources", "inbound_messages"}
        assert _CHECKS <= checks, checks
        assert _INDEXES | _SOURCE_OBJECTS <= indexes, indexes
        await _insert_rejected_reason("token_invalid")
        with pytest.raises(IntegrityError):
            await _insert_rejected_reason("Not A Code")
        _alembic("downgrade", down)
        tables, _checks, _indexes = await _state()
        assert tables == set()
        _alembic("upgrade", revision)
        tables, _checks, _indexes = await _state()
        assert tables == {"mail_sources", "inbound_messages"}
    finally:
        _alembic("upgrade", "head")
