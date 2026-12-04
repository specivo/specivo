"""Passage link ranges carry offsets: where the words begin in the first passage and stop in the last.

Create Date: 2026-12-04
Revision ID: 0117
Revises: 0116

Replaces the check constraint ``ck_passage_links_span``. A link to one
passage keeps its rule (a span of it, both ends set, or the whole passage,
both NULL). A range (``end_passage_id`` set) may now hold ``span_start``,
the offset in its first passage where its words begin (NULL: at its start,
never 0), and ``span_end``, the offset in its last passage where they stop
(NULL: at its end), each on its own (``specivo.services.passage_link_extents``).
Existing ranges have neither, which means whole passages, as before: no row
changes and nothing needs to be run after the upgrade.

Core tables only (no ``conv`` table is touched).

Downgrade: clears the offsets of every range (they quote whole passages
again; ``span_dropped_at`` says when, as for an edit) and puts the old
constraint back.
"""

from __future__ import annotations

from alembic import op

revision = "0117"
down_revision = "0116"
branch_labels = None
depends_on = None

_NAME = "ck_passage_links_span"
_OLD = (
    "(span_start IS NULL AND span_end IS NULL) OR "
    "(span_start IS NOT NULL AND span_end IS NOT NULL AND span_start >= 0 AND span_end > span_start"
    " AND end_passage_id IS NULL)"
)
# The same as specivo.models.passage_link.SPAN_CHECK_SQL, copied so a later change of the model leaves this as it ran.
_NEW = (
    "(end_passage_id IS NULL AND ((span_start IS NULL AND span_end IS NULL) OR "
    "(span_start IS NOT NULL AND span_end IS NOT NULL AND span_start >= 0 AND span_end > span_start))) OR "
    "(end_passage_id IS NOT NULL AND (span_start IS NULL OR span_start > 0) AND (span_end IS NULL OR span_end > 0))"
)


def upgrade() -> None:
    op.drop_constraint(_NAME, "passage_links", type_="check")
    op.create_check_constraint(_NAME, "passage_links", _NEW)


def downgrade() -> None:
    op.drop_constraint(_NAME, "passage_links", type_="check")
    op.execute(
        "UPDATE passage_links SET span_start = NULL, span_end = NULL,"
        " span_dropped_at = COALESCE(span_dropped_at, now())"
        " WHERE end_passage_id IS NOT NULL AND (span_start IS NOT NULL OR span_end IS NOT NULL)"
    )
    op.create_check_constraint(_NAME, "passage_links", _OLD)
