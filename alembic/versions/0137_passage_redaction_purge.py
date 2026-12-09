"""Transcript redaction purge: who purged a redaction's hidden text, and when.

Create Date: 2026-12-10
Revision ID: 0137
Revises: 0136

Touches only schema ``conv``. Adds ``purged_at`` and ``purged_by_id`` (a
user id, no foreign key into core) to ``conv.passage_redactions`` and its
partitions, and lets a purged redaction keep no span and no text
(``ck_passage_redactions_span``), with a new check that a purge names both
who and when (``ck_passage_redactions_purged``). No existing row changes on
upgrade; nothing needs to be run after it.

Downgrade: drops both columns. A purged redaction then looks like a
redaction of a passage's history only (no span, no text), which the older
check allows; its text stays gone.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

from alembic import op

revision = "0137"
down_revision = "0136"
branch_labels = None
depends_on = None

_OLD_SPAN_CHECK = (
    '(start IS NULL AND "end" IS NULL AND text IS NULL) OR '
    '(start IS NOT NULL AND "end" IS NOT NULL AND text IS NOT NULL AND start >= 0 AND "end" > start)'
)
_NEW_SPAN_CHECK = (
    '(start IS NULL AND "end" IS NULL AND text IS NULL) OR '
    '(purged_at IS NULL AND start IS NOT NULL AND "end" IS NOT NULL AND text IS NOT NULL '
    'AND start >= 0 AND "end" > start)'
)
_PURGED_CHECK = "(purged_at IS NULL) = (purged_by_id IS NULL)"


def _span_check(sql: str) -> None:
    op.execute("ALTER TABLE conv.passage_redactions DROP CONSTRAINT ck_passage_redactions_span")
    op.execute(f"ALTER TABLE conv.passage_redactions ADD CONSTRAINT ck_passage_redactions_span CHECK ({sql})")


def upgrade() -> None:
    op.execute("ALTER TABLE conv.passage_redactions ADD COLUMN purged_at TIMESTAMPTZ")
    op.execute("ALTER TABLE conv.passage_redactions ADD COLUMN purged_by_id INTEGER")
    _span_check(_NEW_SPAN_CHECK)
    op.execute(
        f"ALTER TABLE conv.passage_redactions ADD CONSTRAINT ck_passage_redactions_purged CHECK ({_PURGED_CHECK})"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE conv.passage_redactions DROP CONSTRAINT ck_passage_redactions_purged")
    _span_check(_OLD_SPAN_CHECK)
    op.execute("ALTER TABLE conv.passage_redactions DROP COLUMN purged_by_id")
    op.execute("ALTER TABLE conv.passage_redactions DROP COLUMN purged_at")
