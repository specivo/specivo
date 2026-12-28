"""Search over conversations: the chunks of what was said and written, and their embeddings.

Create Date: 2026-12-28
Revision ID: 0254
Revises: 0252

Touches only schema ``conv``:

- ``conv.passage_chunks``: the text of one turn (one speaker, one thread) as
  it is searched, with its full-text vector and the passages it covers.
- ``conv.passage_embeddings``: a chunk's vector per embedding model. The model
  is an id without a foreign key; the vector index of each model is made per
  partition by the application.
- Both are partitioned like the passages, by kind and by the month in the
  chunk's id, so a month is dropped with its search data. A kind that has a
  partition of ``conv.passages`` gets one here, with its default partition;
  the daily partition task makes the months.
- ``conv.conversations.search_index_version``: 0 for every conversation that
  exists. The worker indexes those by itself after the upgrade.

Downgrade drops all of it. The passages are not touched.
"""

from __future__ import annotations

from alembic import op

revision = "0254"
down_revision = "0252"
branch_labels = None
depends_on = None

#: Table and range column.
_TABLES = (("passage_chunks", "id"), ("passage_embeddings", "chunk_id"))


def _chunks() -> None:
    op.execute(
        """
        CREATE TABLE conv.passage_chunks (
            kind VARCHAR(8) NOT NULL,
            id UUID NOT NULL,
            conversation_id BIGINT NOT NULL,
            project_id INTEGER NOT NULL,
            thread_id BIGINT,
            speaker_id BIGINT,
            passage_ids UUID[] NOT NULL,
            first_number INTEGER NOT NULL,
            last_number INTEGER NOT NULL,
            occurred_from TIMESTAMPTZ NOT NULL,
            occurred_to TIMESTAMPTZ NOT NULL,
            start_ms INTEGER,
            content TEXT NOT NULL,
            search_vector TSVECTOR NOT NULL,
            CONSTRAINT passage_chunks_pkey PRIMARY KEY (kind, id),
            CONSTRAINT fk_passage_chunks_conversation FOREIGN KEY (conversation_id, kind)
                REFERENCES conv.conversations (id, kind) ON DELETE CASCADE
        ) PARTITION BY LIST (kind)
        """
    )
    op.execute(
        "CREATE INDEX ix_passage_chunks_conversation_occurred ON conv.passage_chunks (conversation_id, occurred_from)"
    )
    op.execute(
        "CREATE INDEX ix_passage_chunks_speaker_id ON conv.passage_chunks (speaker_id) WHERE speaker_id IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_passage_chunks_search_vector ON conv.passage_chunks USING gin (search_vector)")


def _embeddings() -> None:
    op.execute(
        """
        CREATE TABLE conv.passage_embeddings (
            kind VARCHAR(8) NOT NULL,
            chunk_id UUID NOT NULL,
            model_id INTEGER NOT NULL,
            embedding HALFVEC NOT NULL,
            CONSTRAINT passage_embeddings_pkey PRIMARY KEY (kind, chunk_id, model_id),
            CONSTRAINT fk_passage_embeddings_chunk FOREIGN KEY (kind, chunk_id)
                REFERENCES conv.passage_chunks (kind, id) ON DELETE CASCADE
        ) PARTITION BY LIST (kind)
        """
    )


def _kinds() -> None:
    """The list partition and its default for every kind the passages have one for."""
    for table, key in _TABLES:
        op.execute(
            f"""
            DO $$
            DECLARE k text;
            BEGIN
                FOREACH k IN ARRAY ARRAY['meeting', 'chat', 'email'] LOOP
                    IF to_regclass('conv.passages_' || k) IS NOT NULL THEN
                        EXECUTE format('CREATE TABLE conv.%I PARTITION OF conv.{table} FOR VALUES IN (%L)'
                                       ' PARTITION BY RANGE ({key})', '{table}_' || k, k);
                        EXECUTE format('CREATE TABLE conv.%I PARTITION OF conv.%I DEFAULT',
                                       '{table}_' || k || '_default', '{table}_' || k);
                    END IF;
                END LOOP;
            END $$
            """
        )


def upgrade() -> None:
    _chunks()
    _embeddings()
    _kinds()
    op.execute("ALTER TABLE conv.conversations ADD COLUMN search_index_version SMALLINT NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE conv.conversations DROP COLUMN search_index_version")
    for table, _key in reversed(_TABLES):
        op.execute(f"DROP TABLE conv.{table}")
