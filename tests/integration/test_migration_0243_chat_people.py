"""Chat people (0243): the accounts are read from the chats' speakers, and the tables come and go."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0243_chat_people.py"
_PROJECT = 9_243_100
_TABLES = {"identities", "identity_memory", "link_codes", "member_removals"}


def _run(connection: Connection, sql: str, **params: object) -> list:
    result = connection.execute(text(sql), params)
    return list(result.all()) if result.returns_rows else []


def _tables(connection: Connection) -> set[str]:
    rows = _run(connection, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'conv'")
    return {row[0] for row in rows} & _TABLES


def _speaker(connection: Connection, chat: int, account: str | None, label: str, updated: str) -> None:
    _run(
        connection,
        "INSERT INTO conv.speakers (conversation_id, label, label_normalized, external_user_id, created_at, updated_at)"
        " VALUES (:c, CAST(:l AS varchar), lower(CAST(:l AS varchar)), :a, CAST(:u AS text)::timestamptz,"
        " CAST(:u AS text)::timestamptz)",
        c=chat,
        l=label,
        a=account,
        u=updated,
    )


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert _tables(connection) == set()
        source = _run(
            connection,
            "INSERT INTO conv.sources (kind, name, lock_version) VALUES ('telegram', 'Harbour bot', 1) RETURNING id",
        )[0][0]
        chats = [
            _run(
                connection,
                "INSERT INTO conv.conversations (project_id, kind, number, lock_version, source_id, external_chat_id,"
                " last_message_at) VALUES (:p, 'chat', CAST(:n AS bigint), 1, :s, CAST(CAST(:n AS bigint) AS text),"
                " '2026-12-09T03:00:00Z')"
                " RETURNING id",
                p=_PROJECT,
                n=n,
                s=src,
            )[0][0]
            for n, src in ((1, source), (2, source), (3, None))
        ]
        _speaker(connection, chats[0], "501", "Dana Older", "2026-12-03T03:00:00Z")
        _speaker(connection, chats[1], "501", "Dana Wong", "2026-12-04T03:00:00Z")
        _speaker(connection, chats[0], "502", "Unknown sender", "2026-12-03T03:00:00Z")
        _speaker(connection, chats[2], None, "Typed by hand", "2026-12-03T03:00:00Z")
        migration["upgrade"]()
    assert _tables(connection) == _TABLES
    rows = _run(
        connection,
        "SELECT external_user_id, display_name, user_id, verified_at, do_not_record, first_seen_at::date::text,"
        " last_seen_at::date::text FROM conv.identities WHERE source_id = :s ORDER BY external_user_id",
        s=source,
    )
    assert [tuple(r) for r in rows] == [
        ("501", "Dana Wong", None, None, False, "2026-12-03", "2026-12-09"),
        ("502", None, None, None, False, "2026-12-03", "2026-12-09"),
    ]


def _exercise_retired(connection: Connection) -> None:
    """Two speakers of one account survive the way down, the retired one out of the way of later messages."""
    migration = run_path(str(_VERSION))
    with Operations.context(MigrationContext.configure(connection)):
        chat = _run(
            connection,
            "INSERT INTO conv.conversations (project_id, kind, number, lock_version) VALUES (:p, 'chat', 9, 1)"
            " RETURNING id",
            p=_PROJECT,
        )[0][0]
        _speaker(connection, chat, "5" * 200, "Dana Wong", "2026-12-03T03:00:00Z")
        retired = _run(
            connection,
            "UPDATE conv.speakers SET retired_at = now(), user_id = 7, mapped_by = 'auto' WHERE conversation_id = :c"
            " RETURNING id",
            c=chat,
        )[0][0]
        _speaker(connection, chat, "5" * 200, "Dana Wong", "2026-12-04T03:00:00Z")
        migration["downgrade"]()
        accounts = "SELECT external_user_id, user_id FROM conv.speakers WHERE conversation_id = :c ORDER BY id"
        expected = [("5" * 175 + f"#{retired}", 7), ("5" * 200, None)]
        assert [tuple(r) for r in _run(connection, accounts, c=chat)] == expected
        migration["upgrade"]()
        assert [tuple(r) for r in _run(connection, accounts, c=chat)] == expected


async def test_retired_speakers_go_down_and_up(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise_retired(session.connection()))


async def test_the_accounts_come_from_the_speakers(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise(session.connection()))
