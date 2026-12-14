"""Trigram index on issue subjects, for issue autocomplete.

Create Date: 2026-12-14
Revision ID: 0146
Revises: 0145

Issue autocomplete matches the subject with ``ILIKE '%q%'``, which no B-tree
can serve: every keystroke read the whole ``issues`` table. A GIN index with
``pg_trgm``'s ``gin_trgm_ops`` (the extension is installed by 0052) answers
it for a term of three characters or more; autocomplete no longer matches
subjects on shorter terms, and matches keys by project key and number.

Building takes a ``SHARE`` lock on ``issues`` (reads go on, writes wait),
held until the whole upgrade commits. A trigram GIN index is slower to build
than a B-tree: 0.3 s for 200,000 short subjects in a test; budget up to a
minute per million issues with long subjects or a small
``maintenance_work_mem``. A large instance can build it
beforehand without blocking writes, with the same name, and the upgrade then
skips it::

    CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_issues_subject_trgm
        ON issues USING gin (subject gin_trgm_ops);

Downgrade drops the index.
"""

from alembic import op

revision = "0146"
down_revision = "0145"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS ix_issues_subject_trgm ON issues USING gin (subject gin_trgm_ops)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_issues_subject_trgm")
