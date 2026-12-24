"""Quote copies: also record issues made from action items, and decisions whose source is an excerpt.

Create Date: 2026-12-23
Revision ID: 0180
Revises: 0179

``passage_quote_copies`` gets a second target, ``decision_id`` (``ON DELETE
CASCADE``, partial index); ``issue_id`` becomes nullable and every row names
exactly one of the two (``ck_passage_quote_copies_one_target``). A redaction
lists the decisions holding a copy next to the issues
(``specivo.services.quote_copies``).

Backfill, every row ``unknown`` (the item may hold words of any passage of
the meeting, so every redaction of the meeting lists it):

- each decision whose source is an excerpt of a meeting
  (``source_excerpt_id`` with ``source_meeting_id``): marked from a selection
  or named by a passage ref, its title and statement may hold the words;
- each issue made from an action item: its subject is the item's text,
  which may be the transcript's words. Whether the text came from the
  transcript cannot be known (an item's excerpt is cleared when its
  passages go, an item typed by hand may repeat what was said, and a
  transcript imported later may hold the words typed during the meeting),
  so every such issue is recorded.

``copied_numbers`` and ``copied_parts`` are what the excerpt covers now
(both ends of each part and the passages between them), for information
only; empty for an item without an excerpt. ``created_at`` is the
decision's, or the issue's. Decisions whose excerpt was already cleared
(its passages deleted) are not found: nothing records that they had one.
Nothing needs to be run after it.

Downgrade: deletes the decision rows, drops ``decision_id`` and the check,
and makes ``issue_id`` NOT NULL again. The action-item issue rows stay: in
the older release they read as ``unknown`` copies of their issue, which
lists them on a redaction as before. The issues and decisions are not
touched either way.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

from alembic import op

revision = "0180"
down_revision = "0179"
branch_labels = None
depends_on = None

# The items to record, the numbers each one's excerpt covers now (both ends of every part, and the passages of
# the same conversation between them in reading order), and the excerpt's parts. Parts and passages are joined
# on the meeting's conversation too.
_BACKFILL = """
WITH sources AS (
    SELECT m.conversation_id, NULL::integer AS issue_id, d.id AS decision_id,
           d.source_excerpt_id AS excerpt_id, d.created_at
    FROM decisions d
    JOIN meetings m ON m.id = d.source_meeting_id
    WHERE d.source_excerpt_id IS NOT NULL
    UNION ALL
    SELECT m.conversation_id, a.issue_id, NULL::integer, a.excerpt_id, i.created_at
    FROM meeting_action_items a
    JOIN meetings m ON m.id = a.meeting_id
    JOIN issues i ON i.id = a.issue_id
    -- A downgrade keeps these rows: upgrading again adds none twice.
    WHERE NOT EXISTS (
        SELECT 1 FROM passage_quote_copies q
        WHERE q.issue_id = a.issue_id AND q.conversation_id = m.conversation_id AND q.quote_copy = 'unknown'
    )
),
excerpts AS (
    SELECT DISTINCT excerpt_id, conversation_id FROM sources WHERE excerpt_id IS NOT NULL
),
covered AS (
    SELECT x.excerpt_id, x.conversation_id, array_agg(DISTINCT n.number ORDER BY n.number) AS numbers
    FROM excerpts x
    JOIN conv.excerpt_parts ep ON ep.excerpt_id = x.excerpt_id AND ep.conversation_id = x.conversation_id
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
    GROUP BY x.excerpt_id, x.conversation_id
),
parts AS (
    SELECT x.excerpt_id, x.conversation_id,
           jsonb_agg(
               jsonb_build_object(
                   'from', ep.passage_number,
                   'to', ep.end_passage_number,
                   'span_start', ep.span_start,
                   'span_end', ep.span_end
               ) ORDER BY ep.position
           ) AS parts
    FROM excerpts x
    JOIN conv.excerpt_parts ep ON ep.excerpt_id = x.excerpt_id AND ep.conversation_id = x.conversation_id
    GROUP BY x.excerpt_id, x.conversation_id
)
INSERT INTO passage_quote_copies
    (conversation_id, issue_id, decision_id, link_id, quote_copy, copied_numbers, copied_parts, created_at)
SELECT s.conversation_id, s.issue_id, s.decision_id, NULL, 'unknown',
       COALESCE(covered.numbers, ARRAY[]::integer[]), parts.parts, s.created_at
FROM sources s
LEFT JOIN covered ON covered.excerpt_id = s.excerpt_id AND covered.conversation_id = s.conversation_id
LEFT JOIN parts ON parts.excerpt_id = s.excerpt_id AND parts.conversation_id = s.conversation_id
ORDER BY s.created_at, s.issue_id, s.decision_id
"""


def upgrade() -> None:
    op.execute("ALTER TABLE passage_quote_copies ALTER COLUMN issue_id DROP NOT NULL")
    op.execute(
        "ALTER TABLE passage_quote_copies ADD COLUMN decision_id INTEGER REFERENCES decisions (id) ON DELETE CASCADE"
    )
    op.execute(
        "ALTER TABLE passage_quote_copies ADD CONSTRAINT ck_passage_quote_copies_one_target"
        " CHECK (num_nonnulls(issue_id, decision_id) = 1)"
    )
    op.execute(
        "CREATE INDEX ix_passage_quote_copies_decision_id ON passage_quote_copies (decision_id)"
        " WHERE decision_id IS NOT NULL"
    )
    op.execute(_BACKFILL)


def downgrade() -> None:
    op.execute("DELETE FROM passage_quote_copies WHERE decision_id IS NOT NULL")
    op.execute("DROP INDEX ix_passage_quote_copies_decision_id")
    op.execute("ALTER TABLE passage_quote_copies DROP CONSTRAINT ck_passage_quote_copies_one_target")
    op.execute("ALTER TABLE passage_quote_copies DROP COLUMN decision_id")
    op.execute("ALTER TABLE passage_quote_copies ALTER COLUMN issue_id SET NOT NULL")
