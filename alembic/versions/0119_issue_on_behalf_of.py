"""Issues record the person an agent created them for.

Create Date: 2026-12-04
Revision ID: 0119
Revises: 0118

Adds ``issues.on_behalf_of_id`` (nullable, ``ON DELETE SET NULL``) and its
partial index. ``IssueService.create`` sets it when a service account working
for a person creates an issue (REST, MCP, recurring generation); under the
``own`` issue visibility such an issue counts as that person's own.

Backfill: an issue gets the person its creation journal names. That journal
is the issue's first entry, written by the issue's author in the transaction
that created the issue (same ``created_at``: both take the transaction's
``now()``), whose ``on_behalf_of_id`` names somebody other than the author.
Issues created without a description and not by the recurring generator have
no such entry and keep NULL; so do issues people created and issues of
autonomous agents.

Downgrade: drops the index and the column (its foreign key goes with it).
A second upgrade restores the values of the issues that have a creation
journal; the others keep NULL.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0119"
down_revision = "0118"
branch_labels = None
depends_on = None

_TABLE = "issues"
_COLUMN = "on_behalf_of_id"
_INDEX = "ix_issues_on_behalf_of_id"

_BACKFILL = """
    UPDATE issues AS i
       SET on_behalf_of_id = first.on_behalf_of_id
      FROM (
            SELECT DISTINCT ON (j.issue_id) j.issue_id, j.user_id, j.on_behalf_of_id, j.created_at
              FROM journals AS j
             WHERE j.issue_id IS NOT NULL
             ORDER BY j.issue_id, j.sequence
           ) AS first
     WHERE first.issue_id = i.id
       AND first.user_id = i.author_id
       AND first.created_at = i.created_at
       AND first.on_behalf_of_id IS NOT NULL
       AND first.on_behalf_of_id <> i.author_id
"""


def upgrade() -> None:
    op.add_column(
        _TABLE, sa.Column(_COLUMN, sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    )
    op.create_index(_INDEX, _TABLE, [_COLUMN], postgresql_where=sa.text(f"{_COLUMN} IS NOT NULL"))
    op.execute(_BACKFILL)


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, _COLUMN)
