"""Passage quote copies: record the quote copied into an issue created from passages.

Create Date: 2026-12-22
Revision ID: 0179
Revises: 0178

Adds ``passage_quote_copies`` (``specivo.models.passage_quote_copy``): one
row per issue created from passages (``copied`` when the service copied the
quote, else ``unknown``), with the selected passage numbers (``copied_numbers``) and the excerpt's parts
then (``copied_parts``). It outlives the ``created_from`` link (``link_id``
is set to NULL when the link goes) and goes with the issue (``ON DELETE
CASCADE``) or the meeting's transcript. A redaction lists the issues whose
copy may hold the redacted words (``specivo.services.quote_copies``).

Backfill: earlier releases did not record whether "Copy the quote" was
ticked, and an issue's text cannot tell it reliably (the description may
have been edited since, the passage text too, and the first version stays
in the issue's history either way). So every existing ``created_from`` link
to an issue gets a row with ``quote_copy = 'unknown'``: the issue may hold
words of any passage of the meeting, and every redaction of that meeting
lists it. ``copied_numbers`` and ``copied_parts`` are what the link's excerpt
covers now (both ends of each part and the passages between them),
for information only: the words copied then may have been other ones.
``created_at`` is the link's. Nothing needs to be run after it.

Downgrade: drops the table; the record of the copies goes (the older
release does not keep it). The issues are not touched either way.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

from alembic import op

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None

# The numbers each created_from link's excerpt covers now: both ends of every part, and the passages of the
# same conversation between them in reading order. Parts and passages are joined on the link's conversation too.
_BACKFILL = """
WITH covered AS (
    SELECT l.id AS link_id, array_agg(DISTINCT n.number ORDER BY n.number) AS numbers
    FROM passage_links l
    JOIN conv.excerpt_parts ep ON ep.excerpt_id = l.excerpt_id AND ep.conversation_id = l.conversation_id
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
    WHERE l.link_type = 'created_from' AND l.target_issue_id IS NOT NULL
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
    JOIN conv.excerpt_parts ep ON ep.excerpt_id = l.excerpt_id AND ep.conversation_id = l.conversation_id
    WHERE l.link_type = 'created_from' AND l.target_issue_id IS NOT NULL
    GROUP BY l.id
)
INSERT INTO passage_quote_copies
    (conversation_id, issue_id, link_id, quote_copy, copied_numbers, copied_parts, created_at)
SELECT l.conversation_id, l.target_issue_id, l.id, 'unknown',
       COALESCE(covered.numbers, ARRAY[]::integer[]), parts.parts, l.created_at
FROM passage_links l
LEFT JOIN covered ON covered.link_id = l.id
LEFT JOIN parts ON parts.link_id = l.id
WHERE l.link_type = 'created_from' AND l.target_issue_id IS NOT NULL
ORDER BY l.id
"""


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE passage_quote_copies (
            id SERIAL PRIMARY KEY,
            conversation_id BIGINT NOT NULL,
            issue_id INTEGER NOT NULL REFERENCES issues (id) ON DELETE CASCADE,
            link_id INTEGER REFERENCES passage_links (id) ON DELETE SET NULL,
            quote_copy VARCHAR(8) NOT NULL,
            copied_numbers INTEGER[] NOT NULL,
            copied_parts JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_passage_quote_copies_quote_copy CHECK (quote_copy IN ('copied', 'unknown'))
        )
        """
    )
    op.execute("CREATE INDEX ix_passage_quote_copies_conversation_id ON passage_quote_copies (conversation_id)")
    op.execute("CREATE INDEX ix_passage_quote_copies_issue_id ON passage_quote_copies (issue_id)")
    op.execute(
        "CREATE INDEX ix_passage_quote_copies_link_id ON passage_quote_copies (link_id) WHERE link_id IS NOT NULL"
    )
    op.execute(_BACKFILL)


def downgrade() -> None:
    op.execute("DROP TABLE passage_quote_copies")
