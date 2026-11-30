"""Migration 0092 replaces the notification tables with the structured shape, and round-trips.

After the upgrade ``notifications`` has typed links, ``data``, read and done
states and the e-mail columns, no column for a title, body, subject or comment
text, the inbox, unread-group, e-mail and foreign key indexes, and the foreign
keys delete as described. ``notification_preferences`` is one row per user,
project and category. The downgrade restores the 0.15.0 shape.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way.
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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0092_notification_model.py"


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


async def _rows(sql: str) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            return list((await conn.execute(text(sql))).all())
    finally:
        await engine.dispose()


async def _columns(table: str) -> set[str]:
    return {
        r[0] for r in await _rows(f"SELECT column_name FROM information_schema.columns WHERE table_name = '{table}'")
    }


async def _indexes(table: str) -> dict[str, str]:
    return dict(await _rows(f"SELECT indexname, indexdef FROM pg_indexes WHERE tablename = '{table}'"))


async def _deletes(table: str) -> dict[str, str]:
    return dict(
        await _rows(
            "SELECT a.attname, c.confdeltype::text FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
            f"WHERE c.conrelid = '{table}'::regclass AND c.contype = 'f'"
        )
    )


async def test_the_notification_tables_are_replaced_and_the_downgrade_round_trips() -> None:
    revision, down = _revisions()
    try:
        _alembic("downgrade", down)
        assert {"title", "body", "is_read", "entity_type"} <= await _columns("notifications")
        assert {"event_type", "channels"} <= await _columns("notification_preferences")

        _alembic("upgrade", revision)
        columns = await _columns("notifications")
        assert columns == {
            "id",
            "user_id",
            "kind",
            "reason",
            "project_id",
            "issue_id",
            "journal_id",
            "actor_id",
            "group_key",
            "event_count",
            "data",
            "read_at",
            "done_at",
            "last_event_at",
            "email_due_at",
            "emailed_event_count",
            "created_at",
            "updated_at",
        }
        assert not columns & {"title", "body", "subject", "notes", "text", "excerpt"}

        indexes = await _indexes("notifications")
        assert "(user_id, last_event_at DESC, id DESC)" in indexes["ix_notifications_inbox"]
        unread = indexes["uq_notifications_unread_group"]
        assert "UNIQUE" in unread and "(user_id, group_key)" in unread
        assert "read_at IS NULL" in unread and "done_at IS NULL" in unread
        assert "email_due_at IS NOT NULL" in indexes["ix_notifications_email_due_at"]
        for column in ("project_id", "issue_id", "journal_id", "actor_id"):
            assert f"ix_notifications_{column}" in indexes

        # c = CASCADE, n = SET NULL
        assert await _deletes("notifications") == {
            "user_id": "c",
            "project_id": "c",
            "issue_id": "c",
            "journal_id": "n",
            "actor_id": "n",
        }

        assert await _columns("notification_preferences") == {
            "id",
            "user_id",
            "project_id",
            "category",
            "in_app",
            "email",
            "created_at",
            "updated_at",
        }
        unique = await _rows(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'uq_notification_preferences_user_project_category'"
        )
        assert "NULLS NOT DISTINCT" in unique[0][0]
        assert "channel_key" in await _columns("notification_channel_configs")

        _alembic("downgrade", down)
        assert {"title", "body", "is_read"} <= await _columns("notifications")
        assert "category" not in await _columns("notification_preferences")
    finally:
        _alembic("upgrade", "head")
