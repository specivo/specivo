"""Clear the text of previously replaced meeting transcripts.

Revision ID: 0264
Revises: 0262

Keep the history entries, import provenance and purge markers. A replacement's
revision sequence and first passage number identify the old history, including
an undo recorded later against an old passage. Held meetings keep their history
until the hold is cleared. The emptied redactions are marked as emptied by a
replacement, so an administrator can still import into these meetings.
"""

from __future__ import annotations

from alembic import op

revision = "0264"
down_revision = "0262"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Freeze the same range and text fields as conversations/services/purge.py.
    # Lock the conversation rows that an operator would lock to place a hold; an old worker
    # still at work on one fails the migration instead of holding it up without end.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("""
        WITH last_replacement AS (
            SELECT conversation_id, max(seq) AS seq,
                   max((details ->> 'first_number')::integer) AS first_number
            FROM conv.passage_revisions
            WHERE kind = 'meeting' AND action = 'import' AND details ->> 'mode' = 'replace'
            GROUP BY conversation_id
        ), candidates AS MATERIALIZED (
            SELECT r.id, r.conversation_id, r.old_text, r.new_text, r.details
            FROM conv.passage_revisions r
            JOIN last_replacement replacement ON replacement.conversation_id = r.conversation_id
            WHERE r.kind = 'meeting' AND (r.seq < replacement.seq OR r.passage_number < replacement.first_number)
        ), unheld AS MATERIALIZED (
            SELECT c.id
            FROM conv.conversations c
            WHERE c.kind = 'meeting' AND NOT c.legal_hold
              AND c.id IN (SELECT conversation_id FROM candidates)
            ORDER BY c.id
            FOR UPDATE OF c
        ), replaced AS MATERIALIZED (
            SELECT r.* FROM candidates r JOIN unheld u ON u.id = r.conversation_id
        ), removed_originals AS (
            DELETE FROM conv.passage_revision_originals o USING replaced r
            WHERE o.kind = 'meeting' AND o.revision_id = r.id
        ), purged AS (
            UPDATE conv.passage_redactions red
            SET start = NULL, "end" = NULL, text = NULL, attachments = NULL, purged_at = now()
            FROM replaced r
            WHERE red.kind = 'meeting' AND red.conversation_id = r.conversation_id
                AND red.revision_id = r.id AND red.purged_at IS NULL
            RETURNING red.revision_id
        ), cleaned AS (
            SELECT r.id,
                   CASE WHEN r.old_text IS NOT NULL THEN '[erased]' END AS old_text,
                   CASE WHEN r.new_text IS NOT NULL THEN '[erased]' END AS new_text,
                   CASE WHEN r.details IS NOT NULL OR p.revision_id IS NOT NULL THEN
                       coalesce((
                           SELECT jsonb_object_agg(
                               key, CASE WHEN key IN (
                                   'second_text', 'merged_text', 'old_speaker', 'new_speaker', 'merged_speaker'
                               ) AND value <> 'null'::jsonb THEN to_jsonb('[erased]'::text) ELSE value END
                           )
                           FROM jsonb_each(
                               CASE WHEN jsonb_typeof(r.details) = 'object' THEN r.details ELSE '{}'::jsonb END
                           )
                           WHERE key NOT IN ('at', 'requested_at')
                       ), '{}'::jsonb) ||
                       CASE WHEN p.revision_id IS NOT NULL THEN '{"purged": true, "replaced": true}'::jsonb ELSE '{}'::jsonb END
                   END AS details
            FROM replaced r LEFT JOIN purged p ON p.revision_id = r.id
        )
        UPDATE conv.passage_revisions r
        SET old_text = c.old_text, new_text = c.new_text, details = c.details
        FROM cleaned c
        WHERE r.kind = 'meeting' AND r.id = c.id
          AND (r.old_text, r.new_text, r.details) IS DISTINCT FROM (c.old_text, c.new_text, c.details)
    """)


def downgrade() -> None:
    """The removed words cannot be recovered. The old version can read the remaining rows."""
