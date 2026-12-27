"""The baseline migration preserves journal details and distinguishes real edits."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0256_description_baseline.py"


def _exercise_migration(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    statements = (
        "CREATE TEMP TABLE issues (id int, author_id int, created_at timestamptz) ON COMMIT DROP",
        """CREATE TEMP TABLE journals (
            id int, issue_id int, sequence int, user_id int, created_at timestamptz,
            source text, notes text, is_private bool
        ) ON COMMIT DROP""",
        """CREATE TEMP TABLE journal_details (
            id int, journal_id int, property text, prop_key text, old_value text, new_value text
        ) ON COMMIT DROP""",
        "INSERT INTO issues SELECT id, 1, now() FROM generate_series(1, 5) AS id",
        """INSERT INTO journals VALUES
            (1, 1, 1, 1, now(), 'web', NULL, false),
            (2, 2, 1, 1, now() + interval '1 minute', 'api', NULL, false),
            (3, 3, 1, 1, now(), 'web', NULL, false),
            (4, 4, 1, 1, now(), 'web', 'Please review', false),
            (5, 5, 1, 1, now(), 'import', NULL, false)""",
        """INSERT INTO journal_details
            SELECT id, id, 'attr', 'description', NULL, 'Initial description'
            FROM generate_series(1, 5) AS id""",
        "INSERT INTO journal_details VALUES (6, 3, 'attachment', '1', NULL, 'Checklist')",
    )
    for statement in statements:
        connection.execute(text(statement))

    details = text("SELECT * FROM journal_details ORDER BY id")
    before = connection.execute(details).all()
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        assert connection.execute(text("SELECT id FROM journals WHERE is_description_baseline")).scalars().all() == [1]
        migration["downgrade"]()
    assert "is_description_baseline" not in list(connection.execute(text("SELECT * FROM journals")).keys())
    assert connection.execute(details).all() == before


async def test_description_baseline_upgrade_and_downgrade(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise_migration)
