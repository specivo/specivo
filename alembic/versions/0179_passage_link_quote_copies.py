"""Passage links: record the quote copied into an issue created from passages.

Create Date: 2026-12-22
Revision ID: 0179
Revises: 0178

Adds to ``passage_links`` (``specivo.services.quote_copies``):
``quote_copy`` (``copied`` / ``unknown``, NULL: nothing copied),
``quote_copied_at``, ``copied_numbers`` (the passage numbers the copied
words came from) and ``copied_parts`` (the excerpt's parts then), with the
check ``ck_passage_links_quote_copy``. A redaction lists the issues whose
copy took words from the redacted passage's lineage.

Backfill: earlier releases did not record whether "Copy the quote" was
ticked, and an issue's text cannot tell it reliably (the description may
have been edited since, the passage text too, and the first version stays
in the issue's history either way). So every existing ``created_from`` link
is marked ``unknown`` and treated as copied: ``quote_copied_at`` is the
link's ``created_at``, ``copied_numbers`` every passage its excerpt covers
now (both ends of each part and the live passages between them in reading
order), ``copied_parts`` its parts now. A link whose excerpt is gone gets
no numbers and is never listed. Nothing needs to be run after it.

Downgrade: drops the columns and the check; the record of the copies goes
(the older release does not keep it). The issues are not touched either way.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

from alembic import op

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None

_CHECK = (
    "quote_copy IS NULL OR (link_type = 'created_from' AND quote_copy IN ('copied', 'unknown') "
    "AND copied_numbers IS NOT NULL AND quote_copied_at IS NOT NULL)"
)

# The numbers each created_from link's excerpt covers now: both ends of every part, and the live passages
# of the same conversation between them in reading order. Joined on (id, conversation_id), as every read does.
_BACKFILL = """
WITH covered AS (
    SELECT l.id AS link_id, array_agg(DISTINCT n.number ORDER BY n.number) AS numbers
    FROM passage_links l
    JOIN conv.excerpt_parts ep ON ep.excerpt_id = l.excerpt_id
    LEFT JOIN conv.passages ps ON ps.id = ep.passage_id AND ps.conversation_id = ep.conversation_id
    LEFT JOIN conv.passages pe ON pe.id = ep.end_passage_id AND pe.conversation_id = ep.conversation_id
    CROSS JOIN LATERAL (
        SELECT ep.passage_number AS number
        UNION SELECT ep.end_passage_number WHERE ep.end_passage_number IS NOT NULL
        UNION
        SELECT mid.number FROM conv.passages mid
        WHERE ep.end_passage_id IS NOT NULL
          AND mid.kind = ps.kind
          AND mid.conversation_id = ep.conversation_id
          AND mid.position BETWEEN ps.position AND pe.position
    ) n
    WHERE l.link_type = 'created_from'
    GROUP BY l.id
),
parts AS (
    SELECT l.id AS link_id,
           jsonb_agg(
               jsonb_build_object(
                   'from', ep.passage_number,
                   'to', ep.end_passage_number,
                   'span_start', ep.span_start,
                   'span_end', ep.span_end
               ) ORDER BY ep.position
           ) AS parts
    FROM passage_links l
    JOIN conv.excerpt_parts ep ON ep.excerpt_id = l.excerpt_id
    WHERE l.link_type = 'created_from'
    GROUP BY l.id
)
UPDATE passage_links l
SET quote_copy = 'unknown',
    quote_copied_at = l.created_at,
    copied_numbers = COALESCE(covered.numbers, ARRAY[]::integer[]),
    copied_parts = parts.parts
FROM passage_links src
LEFT JOIN covered ON covered.link_id = src.id
LEFT JOIN parts ON parts.link_id = src.id
WHERE l.id = src.id AND l.link_type = 'created_from'
"""


def upgrade() -> None:
    op.execute(
        "ALTER TABLE passage_links "
        "ADD COLUMN quote_copy VARCHAR(8), "
        "ADD COLUMN quote_copied_at TIMESTAMPTZ, "
        "ADD COLUMN copied_numbers INTEGER[], "
        "ADD COLUMN copied_parts JSONB"
    )
    op.execute(_BACKFILL)
    op.execute(f"ALTER TABLE passage_links ADD CONSTRAINT ck_passage_links_quote_copy CHECK ({_CHECK})")


def downgrade() -> None:
    op.execute("ALTER TABLE passage_links DROP CONSTRAINT ck_passage_links_quote_copy")
    op.execute(
        "ALTER TABLE passage_links "
        "DROP COLUMN copied_parts, "
        "DROP COLUMN copied_numbers, "
        "DROP COLUMN quote_copied_at, "
        "DROP COLUMN quote_copy"
    )
