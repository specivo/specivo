"""Files and time entries record the person an agent worked for; time logged by a commit gets its own source.

Create Date: 2026-12-11
Revision ID: 0138
Revises: 0137

Adds ``on_behalf_of_id`` (a user, ``ON DELETE SET NULL``, with a partial
index) to ``attachments`` and ``time_entries``, as ``journals`` and
``issues`` have it: the person an agent (a service account) worked for when
it uploaded the file or logged the time. An agent's file then counts as
that person's own only (not as the own file of whoever the agent works for
later).

Lets ``time_entries.source`` be ``commit``: time logged by a ``KEY-1 @2h``
commit message, which used to be stored as ``manual``.

Upgrade backfills ``attachments.on_behalf_of_id`` where the history says it:
an issue file whose ``attachment`` history entry was written by the file's
author on behalf of a person, and a comment's file whose comment the author
wrote on behalf of a person. Other files stay NULL (they count as nobody's
but the uploader's). Time entries are not backfilled: an older entry does
not say whom it was logged for, and older commit-logged time cannot be told
from typed time. Nothing needs to be run after it.

Downgrade: drops both columns and turns ``commit`` entries back into
``manual``, the value they had before.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0138"
down_revision = "0137"
branch_labels = None
depends_on = None

_TABLES = ("attachments", "time_entries")
_OLD_SOURCES = "source IN ('manual', 'api', 'mcp', 'import')"
_NEW_SOURCES = "source IN ('manual', 'api', 'mcp', 'import', 'commit')"

# A file recorded in an issue's history by its author, in an entry written on behalf of a person: the
# earliest such entry (its upload) when there are several, so the backfill is deterministic.
_BACKFILL_FROM_HISTORY = """
UPDATE attachments AS a
   SET on_behalf_of_id = src.on_behalf_of_id
  FROM (
        SELECT DISTINCT ON (d.prop_key, j.user_id) d.prop_key, j.user_id, j.on_behalf_of_id
          FROM journal_details AS d
          JOIN journals AS j ON j.id = d.journal_id
         WHERE d.property = 'attachment'
           AND j.on_behalf_of_id IS NOT NULL
           AND j.on_behalf_of_id <> j.user_id
         ORDER BY d.prop_key, j.user_id, j.id
       ) AS src
 WHERE src.prop_key = a.id::text
   AND src.user_id = a.author_id
   AND a.on_behalf_of_id IS NULL
"""

# A comment's file, uploaded by the comment's author, who wrote the comment on behalf of a person.
_BACKFILL_FROM_COMMENT = """
UPDATE attachments AS a
   SET on_behalf_of_id = j.on_behalf_of_id
  FROM journals AS j
 WHERE a.container_type = 'Journal'
   AND a.container_id = j.id
   AND j.user_id = a.author_id
   AND j.on_behalf_of_id IS NOT NULL
   AND j.on_behalf_of_id <> a.author_id
   AND a.on_behalf_of_id IS NULL
"""


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("on_behalf_of_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_on_behalf_of_id", table, "users", ["on_behalf_of_id"], ["id"], ondelete="SET NULL"
        )
        op.create_index(
            f"ix_{table}_on_behalf_of_id",
            table,
            ["on_behalf_of_id"],
            postgresql_where=sa.text("on_behalf_of_id IS NOT NULL"),
        )
    op.drop_constraint("ck_time_entries_source", "time_entries", type_="check")
    op.create_check_constraint("ck_time_entries_source", "time_entries", _NEW_SOURCES)
    op.execute(_BACKFILL_FROM_HISTORY)
    op.execute(_BACKFILL_FROM_COMMENT)


def downgrade() -> None:
    op.execute("UPDATE time_entries SET source = 'manual' WHERE source = 'commit'")
    op.drop_constraint("ck_time_entries_source", "time_entries", type_="check")
    op.create_check_constraint("ck_time_entries_source", "time_entries", _OLD_SOURCES)
    for table in reversed(_TABLES):
        op.drop_index(f"ix_{table}_on_behalf_of_id", table_name=table)
        op.drop_constraint(f"fk_{table}_on_behalf_of_id", table, type_="foreignkey")
        op.drop_column(table, "on_behalf_of_id")
