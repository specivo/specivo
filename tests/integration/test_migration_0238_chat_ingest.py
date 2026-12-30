"""Chat ingest (0238) comes and goes on real rows: same-named speakers survive both ways."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0238_chat_ingest.py"
_PEOPLE = _VERSION.with_name("0243_chat_people.py")
_PROJECT = 9_238_100


def _labels(connection: Connection, conversation_id: int) -> list[str]:
    rows = connection.scalars(
        text("SELECT label FROM conv.speakers WHERE conversation_id = :c ORDER BY id"), {"c": conversation_id}
    )
    return list(rows)


def _tables(connection: Connection) -> set[str]:
    rows = connection.scalars(
        text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'conv'"
            " AND table_name IN ('sources', 'connect_codes', 'ingest_batches', 'ingest_batches_default')"
        )
    )
    return set(rows)


def _exercise(connection: Connection) -> None:
    migration, people = run_path(str(_VERSION)), run_path(str(_PEOPLE))
    chat = connection.scalar(
        text(
            "INSERT INTO conv.conversations (project_id, kind, number, title, lock_version)"
            " VALUES (:p, 'chat', 1, 'Harbour', 0) RETURNING id"
        ),
        {"p": _PROJECT},
    )
    add = text(
        "INSERT INTO conv.speakers (conversation_id, label, label_normalized, external_user_id)"
        " VALUES (:c, CAST(:l AS text), lower(CAST(:l AS text)), :e) RETURNING id"
    )
    long_name = "D" * 200
    ids = [
        connection.scalar(add, {"c": chat, "l": label, "e": account})
        for label, account in (("Dana", None), ("Dana", "501"), ("Dana", "502"), (long_name, "1"), (long_name, "2"))
    ]
    with Operations.context(MigrationContext.configure(connection)):
        people["downgrade"]()  # its tables refer to the sources
        migration["downgrade"]()
        assert _tables(connection) == set()
        assert _labels(connection, chat) == [
            "Dana",
            f"Dana #{ids[1]}",
            f"Dana #{ids[2]}",
            long_name,
            f"{long_name[: 200 - len(f' #{ids[4]}')]} #{ids[4]}",
        ]
        migration["upgrade"]()
        people["upgrade"]()
    assert _tables(connection) == {"sources", "connect_codes", "ingest_batches", "ingest_batches_default"}
    assert len(_labels(connection, chat)) == 5
    row = connection.execute(
        text("SELECT source_id, cursors, ingest_totals, source_facts FROM conv.conversations WHERE id = :c"),
        {"c": chat},
    ).one()
    assert tuple(row) == (None, {}, {}, {})


async def test_ingest_tables_go_and_come_back(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise(session.connection()))
