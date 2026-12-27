"""Comments of mirrored issues: which Specivo comment copies which comment on the forge.

Create Date: 2026-12-27
Revision ID: 0242
Revises: 0241

- ``mirrored_comments``: one row per forge comment of a link.
- An index for the deletions among the deliveries of a repository.
- ``journals.source`` may also be ``forge``, for what the issue mirror writes.

Downgrade: entries the mirror wrote count as ``web``, the default. The copied
comments stay; without their rows they are not followed any more. Waiting
comment deliveries end without the outsider's text: the older code does not
read them. The ``comments`` switch leaves the stored settings.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0242"
down_revision = "0241"
branch_labels = None
depends_on = None

_SOURCE_CHECK = "ck_journals_source"
_DELETIONS_INDEX = "ix_repository_deliveries_deletions"


def _source_check(sources: str) -> None:
    op.drop_constraint(_SOURCE_CHECK, "journals", type_="check")
    op.create_check_constraint(_SOURCE_CHECK, "journals", f"source IN ({sources})")


def upgrade() -> None:
    _source_check("'web', 'api', 'mcp', 'import', 'email', 'forge'")
    op.create_table(
        "mirrored_comments",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "mirrored_issue_id",
            sa.BigInteger(),
            sa.ForeignKey("mirrored_issues.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("supplied_under", sa.String(64), nullable=False),
        sa.Column("external_id", sa.String(64), nullable=False),
        sa.Column("provider_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("author_id", sa.String(64), nullable=True),
        sa.Column("journal_id", sa.BigInteger(), sa.ForeignKey("journals.id", ondelete="CASCADE"), nullable=True),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("taken", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "uq_mirrored_comments_link_external",
        "mirrored_comments",
        ["mirrored_issue_id", "supplied_under", "external_id"],
        unique=True,
    )
    op.create_index(
        "uq_mirrored_comments_journal_id",
        "mirrored_comments",
        ["journal_id"],
        unique=True,
        postgresql_where=sa.text("journal_id IS NOT NULL"),
    )
    op.create_index(
        _DELETIONS_INDEX,
        "repository_deliveries",
        ["integration_id", sa.text("(payload -> 'issue' ->> 'id')")],
        postgresql_where=sa.text("payload ->> 'action' = 'deleted'"),
    )


def downgrade() -> None:
    op.drop_index(_DELETIONS_INDEX, table_name="repository_deliveries")
    op.execute(
        "UPDATE repository_deliveries SET status = 'ignored', payload = NULL, processed_at = now(), "
        "next_attempt_at = NULL, detail = 'Comments are not mirrored by this version.' "
        "WHERE event = 'issue_comment' AND status = 'accepted'"
    )
    # The older code refuses settings it does not know.
    op.execute(
        "UPDATE repository_integrations SET settings = settings #- '{issue_mirror,comments}' "
        "WHERE settings #> '{issue_mirror,comments}' IS NOT NULL"
    )
    op.drop_table("mirrored_comments")
    op.execute("UPDATE journals SET source = 'web' WHERE source = 'forge'")
    _source_check("'web', 'api', 'mcp', 'import', 'email'")
