"""Search over conversations: the chunks of what was said and written, and their embeddings.

Create Date: 2026-12-28
Revision ID: 0254
Revises: 0255

Touches only schema ``conv``:

- ``conv.passage_chunks``: the text of one turn (one speaker, one thread) as
  it is searched, with its full-text vector and the passages it covers.
- ``conv.passage_embeddings``: a chunk's vector per embedding model. The model
  is an id without a foreign key; the vector index of each model is made per
  partition by the application.
- Both are partitioned like the passages, by kind and by the month in the
  chunk's id, so a month is dropped with its search data. Every partition of
  ``conv.passages``, months included, gets its counterpart here while the
  tables are empty: the history is indexed right after the upgrade, and
  moving a filled month out of a default partition later locks out writers.
- ``conv.conversations.search_index_version``: 0 for every conversation that
  exists. The worker indexes those by itself after the upgrade.

Downgrade drops all of it. The passages are not touched.
"""

from __future__ import annotations

from alembic import op

revision = "0254"
down_revision = "0255"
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
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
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
            project_id INTEGER NOT NULL,
            embedding HALFVEC NOT NULL,
            CONSTRAINT passage_embeddings_pkey PRIMARY KEY (kind, chunk_id, model_id),
            CONSTRAINT fk_passage_embeddings_chunk FOREIGN KEY (kind, chunk_id)
                REFERENCES conv.passage_chunks (kind, id) ON DELETE CASCADE
        ) PARTITION BY LIST (kind)
        """
    )


def _kinds() -> None:
    """The list partition, its default and its months, for every kind the passages have them for."""
    for table, key in _TABLES:
        op.execute(
            f"""
            DO $$
            DECLARE k text; m record;
            BEGIN
                FOREACH k IN ARRAY ARRAY['meeting', 'chat', 'email'] LOOP
                    IF to_regclass('conv.passages_' || k) IS NOT NULL THEN
                        EXECUTE format('CREATE TABLE conv.%I PARTITION OF conv.{table} FOR VALUES IN (%L)'
                                       ' PARTITION BY RANGE ({key})', '{table}_' || k, k);
                        EXECUTE format('CREATE TABLE conv.%I PARTITION OF conv.%I DEFAULT',
                                       '{table}_' || k || '_default', '{table}_' || k);
                        FOR m IN
                            SELECT right(c.relname, 8) AS suffix, pg_get_expr(c.relpartbound, c.oid) AS bounds
                            FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                            WHERE i.inhparent = to_regclass('conv.passages_' || k)
                              AND c.relname ~ '_[0-9]{{4}}_[0-9]{{2}}$'
                        LOOP
                            EXECUTE format('CREATE TABLE conv.%I PARTITION OF conv.%I %s',
                                           '{table}_' || k || m.suffix, '{table}_' || k, m.bounds);
                        END LOOP;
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
