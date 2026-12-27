"""Message changes (0241) come and go on real rows: messages, redactions and purges survive both ways."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0241_chat_message_changes.py"
_PROJECT = 9_241_100


def _run(connection: Connection, sql: str, **params: object) -> list:
    result = connection.execute(text(sql), params)
    return list(result.all()) if result.returns_rows else []


def _new_tables(connection: Connection) -> set[str]:
    rows = _run(
        connection,
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'conv'"
        " AND c.relkind IN ('r', 'p') AND c.relname ~ '^passage_(attachments|reactions)'"
        " AND c.relname !~ '[0-9]{4}_[0-9]{2}$'",
    )
    return {row[0] for row in rows}


def _redaction(connection: Connection, chat: int, *, purged: bool, by: int | None = None) -> str:
    revision = _run(
        connection,
        "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action)"
        " VALUES ('meeting', uuidv7(), :c, 1, 'redact') RETURNING id",
        c=chat,
    )[0][0]
    return _run(
        connection,
        'INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start, "end",'
        " text, purged_at, purged_by_id) VALUES ('meeting', uuidv7(), :c, 1, :r, CAST(:s AS int), CAST(:e AS int),"
        " CAST(:t AS text), CASE WHEN :p THEN now() END, :by) RETURNING id",
        c=chat,
        r=revision,
        s=None if purged else 0,
        e=None if purged else 4,
        t=None if purged else "7731",
        p=purged,
        by=by,
    )[0][0]


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    # A meeting: its partitions, defaults included, are there on every database.
    chat = _run(
        connection,
        "INSERT INTO conv.conversations (project_id, kind, number, title, lock_version)"
        " VALUES (:p, 'meeting', 1, 'Harbour', 0) RETURNING id",
        p=_PROJECT,
    )[0][0]
    passage = _run(
        connection,
        "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at, text_origin,"
        " text, lock_version) VALUES ('meeting', uuidv7(), :c, :p, 1, 1, now(), 'typed', '[redacted]', 1) RETURNING id",
        c=chat,
        p=_PROJECT,
    )[0][0]
    with Operations.context(MigrationContext.configure(connection)):
        after = _new_tables(connection)
        kept = _redaction(connection, chat, purged=False)
        named = _redaction(connection, chat, purged=True, by=7)
        # The account that purged it is gone, and its id with it.
        nameless = _redaction(connection, chat, purged=True)
        _run(
            connection,
            "INSERT INTO conv.passage_attachments (kind, passage_id, position, conversation_id, attachment_kind)"
            " VALUES ('meeting', :p, 1, :c, 'photo')",
            p=passage,
            c=chat,
        )
        _run(
            connection,
            "WITH s AS (INSERT INTO conv.speakers (conversation_id, label, label_normalized)"
            " VALUES (:c, 'Dana', 'dana') RETURNING id)"
            " INSERT INTO conv.passage_reactions (kind, passage_id, speaker_id, emoji, conversation_id, changed_at)"
            " SELECT 'meeting', :p, s.id, 'ok', :c, now() FROM s",
            p=passage,
            c=chat,
        )
        _run(connection, "UPDATE conv.passages SET state = 'deleted' WHERE id = :p", p=passage)
        _run(connection, "UPDATE conv.passage_redactions SET attachments = '[]' WHERE id = :id", id=kept)

        migration["downgrade"]()
        assert _new_tables(connection) == set()
        purges = "SELECT id, purged_by_id, text FROM conv.passage_redactions WHERE conversation_id = :c"
        assert {tuple(r) for r in _run(connection, purges, c=chat)} == {
            (kept, None, "7731"),
            (named, 7, None),
            (nameless, 0, None),
        }

        migration["upgrade"]()
    assert _new_tables(connection) == after
    assert {"passage_attachments_meeting", "passage_attachments_meeting_default", "passage_reactions_meeting"} <= after
    assert _run(connection, "SELECT text FROM conv.passages WHERE id = :p", p=passage)[0][0] == "[redacted]"
    assert len(_run(connection, purges, c=chat)) == 3
    # A purged redaction keeps no attachment words.
    with pytest.raises(IntegrityError, match="ck_passage_redactions_purged"), connection.begin_nested():
        _run(connection, "UPDATE conv.passage_redactions SET attachments = '[]' WHERE id = :id", id=named)


async def test_message_changes_go_and_come_back(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise(session.connection()))
