"""The incoming mail administration migration keeps existing mail and sources and undoes cleanly.

Run on temporary copies of ``mail_sources`` and ``inbound_messages`` (as the
0228 test does), so the real tables and their rows are untouched. The two
tables the migration creates exist in the test schema already: they are
dropped inside the test's own transaction first, which the rollback undoes.
"""

from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0230_inbound_mail_admin.py"


#: The ``inbound_messages`` columns the migration's clean-up of purged rows reads and writes.
_MAIL_COLUMNS = (
    "raw_path VARCHAR(100), reason VARCHAR(40), next_attempt_at TIMESTAMPTZ, message_id VARCHAR(998), "
    "subject TEXT, from_name TEXT, from_address VARCHAR(320), envelope_from VARCHAR(320), "
    "envelope_to JSONB NOT NULL DEFAULT '[]'::jsonb, auth_results JSONB, details JSONB NOT NULL DEFAULT '{}'::jsonb"
)
_MAIL_COLUMN_NAMES = {part.split()[0] for part in _MAIL_COLUMNS.split(", ") if part and not part[0].isdigit()}


def _columns(connection: Connection, table: str) -> set[str]:
    rows = connection.execute(
        text(
            "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = to_regclass(:name) "
            "AND a.attnum > 0 AND NOT a.attisdropped"
        ),
        {"name": f"pg_temp.{table}"},
    )
    return set(rows.scalars().all())


def _exists(connection: Connection, table: str) -> bool:
    return connection.scalar(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": f"public.{table}"}) is True


def _trust(connection: Connection, table: str) -> dict[int, bool]:
    rows = connection.execute(text(f"SELECT id, trust_auth_results FROM pg_temp.{table} ORDER BY id"))
    return {row_id: trusted for row_id, trusted in rows.all()}


def _prepare(connection: Connection) -> None:
    connection.execute(text("DROP TABLE IF EXISTS public.inbound_reply_tombstones, public.inbound_mail_alerts"))
    connection.execute(
        text("CREATE TEMP TABLE mail_sources (id INTEGER PRIMARY KEY, kind VARCHAR(20) NOT NULL) ON COMMIT DROP")
    )
    connection.execute(
        text(
            "CREATE TEMP TABLE inbound_messages ("
            "id INTEGER PRIMARY KEY, source_id INTEGER REFERENCES mail_sources (id), status VARCHAR(20) NOT NULL, "
            f"{_MAIL_COLUMNS}"
            ") ON COMMIT DROP"
        )
    )
    connection.execute(text("INSERT INTO pg_temp.mail_sources VALUES (1, 'imap'), (2, 'http'), (3, 'imap')"))
    connection.execute(
        text(
            "INSERT INTO pg_temp.inbound_messages (id, source_id, status, raw_path) VALUES "
            "(1, 1, 'received', 'a'), (2, 1, 'processing', 'b'), (3, 1, 'failed', 'c'), (4, 1, 'processed', 'd'), "
            "(5, 2, 'received', 'e'), (6, NULL, 'received', 'f'), (7, 3, 'rejected', 'g'), (8, 2, 'failed', 'h')"
        )
    )


def _exercise_migration(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    _prepare(connection)
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()

        # Header trust: IMAP sources trust it, HTTP sources do not.
        assert _trust(connection, "mail_sources") == {1: True, 2: False, 3: True}
        # Waiting mail takes its source's choice; finished mail and mail without a source are not trusted.
        assert _trust(connection, "inbound_messages") == {
            1: True,
            2: True,
            3: True,
            4: False,
            5: False,
            6: False,
            7: False,
            8: False,
        }
        # The storage share starts as an equal share (NULL) and refuses a negative one.
        assert connection.scalar(text("SELECT count(*) FROM pg_temp.mail_sources WHERE storage_share_mb IS NULL")) == 3
        connection.execute(text("UPDATE pg_temp.mail_sources SET storage_share_mb = 0 WHERE id = 2"))
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(text("UPDATE pg_temp.mail_sources SET storage_share_mb = -1 WHERE id = 1"))
        # The new tables exist with their keys.
        assert _exists(connection, "inbound_reply_tombstones")
        assert _exists(connection, "inbound_mail_alerts")
        connection.execute(text("INSERT INTO inbound_mail_alerts (key, sent_at) VALUES ('source_failing:1', now())"))
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(
                text("INSERT INTO inbound_mail_alerts (key, sent_at) VALUES ('source_failing:1', now())")
            )

        migration["downgrade"]()

    assert _columns(connection, "mail_sources") == {"id", "kind"}
    assert _columns(connection, "inbound_messages") == {"id", "source_id", "status", *_MAIL_COLUMN_NAMES}
    assert not _exists(connection, "inbound_reply_tombstones")
    assert not _exists(connection, "inbound_mail_alerts")
    assert connection.execute(text("SELECT id FROM pg_temp.mail_sources ORDER BY id")).scalars().all() == [1, 2, 3]
    assert connection.scalar(text("SELECT count(*) FROM pg_temp.inbound_messages")) == 8

    # Upgrading again after a downgrade gives the same result.
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
    assert _trust(connection, "mail_sources") == {1: True, 2: False, 3: True}


async def test_inbound_mail_admin_upgrade_and_downgrade(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise_migration)


def _tombstone_columns(connection: Connection) -> dict[str, bool]:
    rows = connection.execute(
        text(
            "SELECT column_name, is_nullable = 'NO' FROM information_schema.columns "
            "WHERE table_name = 'inbound_reply_tombstones' ORDER BY column_name"
        )
    )
    return {name: not_null for name, not_null in rows.all()}


def _exercise_tombstone_table(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    _prepare(connection)
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
    assert _tombstone_columns(connection) == {
        "created_at": True,
        "dedupe_key": True,
        "handler": True,
        "id": True,
        "processed_at": True,
        "sender_user_id": True,
    }
    unique = connection.execute(
        text(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = to_regclass('public.inbound_reply_tombstones') AND contype = 'u'"
        )
    )
    assert unique.scalars().all() == ["uq_inbound_reply_tombstones_handler_sender_key"]


async def test_the_tombstone_table_has_the_columns_and_the_unique_key_the_purge_relies_on(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise_tombstone_table)


_AUTH = (
    '{"trusted": true, "authserv_id": "mx.example.org", "dmarc": "pass", '
    '"dkim": [["pass", "example.com"]], "spf": ["pass", "mail.example.com"], "aligned_pass": true}'
)
_DETAILS = '{"skipped_attachments": [{"reason": "too_large", "filename": "plan.pdf"}], "classified_by": "normal"}'


def _mail_fields(connection: Connection, row_id: int) -> tuple:
    return connection.execute(
        text(
            "SELECT message_id, subject, from_name, from_address, envelope_from, envelope_to, auth_results, details "
            "FROM pg_temp.inbound_messages WHERE id = :id"
        ),
        {"id": row_id},
    ).one()


def _exercise_purged_rows(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    _prepare(connection)
    connection.execute(text("DELETE FROM pg_temp.inbound_messages"))
    for row_id, status, raw_path, reason, retry in (
        (1, "processed", None, None, None),  # its file was purged: cleared
        (2, "failed", None, "raw_missing", None),  # failed for good without a file: cleared
        (3, "processed", "kept-file", None, None),  # still has its file: kept
        (4, "rejected", None, "too_large", None),  # logged from its headers only: kept for the daily purge
        (5, "failed", None, "pipeline_error", datetime(2030, 1, 1, tzinfo=UTC)),  # waiting for a retry: kept
    ):
        connection.execute(
            text(
                "INSERT INTO pg_temp.inbound_messages (id, source_id, status, raw_path, reason, next_attempt_at, "
                "message_id, subject, from_name, from_address, envelope_from, envelope_to, auth_results, details) "
                "VALUES (:id, 1, :status, :raw_path, :reason, :retry, 'm1@mail.example.com', "
                "'Quarterly plan', 'Alex Doe', 'alex@example.com', 'alex@example.com', "
                "'[\"tracker@example.com\"]'::jsonb, CAST(:auth AS jsonb), CAST(:details AS jsonb))"
            ),
            {
                "id": row_id,
                "status": status,
                "raw_path": raw_path,
                "reason": reason,
                "retry": retry,
                "auth": _AUTH,
                "details": _DETAILS,
            },
        )
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()

    cleared = (
        None,
        None,
        None,
        None,
        None,
        [],
        {"trusted": True, "dmarc": "pass", "dkim": ["pass"], "spf": "pass", "aligned_pass": True},
        {"skipped_attachments": [{"reason": "too_large"}], "classified_by": "normal"},
    )
    assert tuple(_mail_fields(connection, 1)) == cleared
    assert tuple(_mail_fields(connection, 2)) == cleared
    for kept in (3, 4, 5):
        fields = _mail_fields(connection, kept)
        assert (fields.message_id, fields.subject, fields.from_address) == (
            "m1@mail.example.com",
            "Quarterly plan",
            "alex@example.com",
        ), kept
        assert fields.auth_results["authserv_id"] == "mx.example.org", kept


async def test_rows_purged_before_the_migration_lose_what_they_held_from_the_mail(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise_purged_rows)
