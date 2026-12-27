"""Chat messages that change: attachments, reactions, who joined and left, and what a redaction hides of them.

Create Date: 2026-12-27
Revision ID: 0241
Revises: 0240

Touches only schema ``conv``:

- ``conv.passage_attachments``: what was attached to a message (kind, name,
  type, size, duration, the file's id at the source, the text taken from it).
- ``conv.passage_reactions``: one row per message, speaker and emoji, with
  when it last changed; a reaction taken back stays as ``active`` false, so an
  older event cannot bring it back.
- Both are partitioned like the passages, by kind and by the month in the
  passage's id, and go with their passage. A kind that has a partition of
  ``conv.passages`` gets one here, with its default partition; the daily
  partition task makes the months.
- ``conv.passage_redactions.attachments``: the names and texts of attachments
  a redaction hid.
- A purged redaction no longer has to name who purged it: deleting that
  person's account clears the id.
- ``conv.speakers.joined_at`` and ``left_at``; ``conv.threads.title_at`` and
  ``title_number``: the message a thread's title came from.

Downgrade drops all of it: attachments and reactions are lost, also the
hidden names and texts. Deleted messages stay deleted.
"""

from __future__ import annotations

from alembic import op

revision = "0241"
down_revision = "0240"
branch_labels = None
depends_on = None

_TABLES = ("passage_attachments", "passage_reactions")


def _attachments() -> None:
    op.execute(
        """
        CREATE TABLE conv.passage_attachments (
            kind VARCHAR(8) NOT NULL,
            passage_id UUID NOT NULL,
            position SMALLINT NOT NULL,
            conversation_id BIGINT NOT NULL,
            attachment_kind VARCHAR(8) NOT NULL,
            filename VARCHAR(255),
            content_type VARCHAR(255),
            size BIGINT,
            duration_ms BIGINT,
            external_file_id VARCHAR(500),
            text TEXT,
            CONSTRAINT passage_attachments_pkey PRIMARY KEY (kind, passage_id, position),
            CONSTRAINT fk_passage_attachments_passage FOREIGN KEY (kind, passage_id)
                REFERENCES conv.passages (kind, id) ON DELETE CASCADE,
            CONSTRAINT ck_passage_attachments_kind CHECK (attachment_kind IN
                ('voice', 'audio', 'video', 'photo', 'document', 'sticker', 'other'))
        ) PARTITION BY LIST (kind)
        """
    )


def _reactions() -> None:
    op.execute(
        """
        CREATE TABLE conv.passage_reactions (
            kind VARCHAR(8) NOT NULL,
            passage_id UUID NOT NULL,
            speaker_id BIGINT NOT NULL,
            emoji VARCHAR(64) NOT NULL,
            conversation_id BIGINT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT true,
            changed_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT passage_reactions_pkey PRIMARY KEY (kind, passage_id, speaker_id, emoji),
            CONSTRAINT fk_passage_reactions_passage FOREIGN KEY (kind, passage_id)
                REFERENCES conv.passages (kind, id) ON DELETE CASCADE,
            CONSTRAINT fk_passage_reactions_speaker FOREIGN KEY (speaker_id)
                REFERENCES conv.speakers (id) ON DELETE CASCADE
        ) PARTITION BY LIST (kind)
        """
    )
    op.execute("CREATE INDEX ix_passage_reactions_speaker_id ON conv.passage_reactions (speaker_id)")


def _kinds() -> None:
    """The list partition and its default for every kind the passages have one for."""
    for table in _TABLES:
        op.execute(
            f"""
            DO $$
            DECLARE k text;
            BEGIN
                FOREACH k IN ARRAY ARRAY['meeting', 'chat', 'email'] LOOP
                    IF to_regclass('conv.passages_' || k) IS NOT NULL THEN
                        EXECUTE format('CREATE TABLE conv.%I PARTITION OF conv.{table} FOR VALUES IN (%L)'
                                       ' PARTITION BY RANGE (passage_id)', '{table}_' || k, k);
                        EXECUTE format('CREATE TABLE conv.%I PARTITION OF conv.%I DEFAULT',
                                       '{table}_' || k || '_default', '{table}_' || k);
                    END IF;
                END LOOP;
            END $$
            """
        )


def upgrade() -> None:
    _attachments()
    _reactions()
    _kinds()
    op.execute("ALTER TABLE conv.passage_redactions ADD COLUMN attachments JSONB")
    op.execute("ALTER TABLE conv.passage_redactions DROP CONSTRAINT ck_passage_redactions_purged")
    op.execute(
        "ALTER TABLE conv.passage_redactions ADD CONSTRAINT ck_passage_redactions_purged CHECK"
        " (CASE WHEN purged_at IS NULL THEN purged_by_id IS NULL ELSE attachments IS NULL END)"
    )
    op.execute("ALTER TABLE conv.speakers ADD COLUMN joined_at TIMESTAMPTZ, ADD COLUMN left_at TIMESTAMPTZ")
    op.execute("ALTER TABLE conv.threads ADD COLUMN title_at TIMESTAMPTZ, ADD COLUMN title_number INTEGER")


def downgrade() -> None:
    op.execute("ALTER TABLE conv.threads DROP COLUMN title_at, DROP COLUMN title_number")
    op.execute("ALTER TABLE conv.speakers DROP COLUMN joined_at, DROP COLUMN left_at")
    op.execute("ALTER TABLE conv.passage_redactions DROP CONSTRAINT ck_passage_redactions_purged")
    op.execute("ALTER TABLE conv.passage_redactions DROP COLUMN attachments")
    # The old constraint wants a name for every purge; no user has the id 0.
    op.execute(
        "UPDATE conv.passage_redactions SET purged_by_id = 0 WHERE purged_at IS NOT NULL AND purged_by_id IS NULL"
    )
    op.execute(
        "ALTER TABLE conv.passage_redactions ADD CONSTRAINT ck_passage_redactions_purged"
        " CHECK ((purged_at IS NULL) = (purged_by_id IS NULL))"
    )
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE conv.{table}")
