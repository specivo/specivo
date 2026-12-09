"""The curated glossary: concept descriptions, curation and archive columns, concept terms, mention counts.

Create Date: 2026-12-09
Revision ID: 0130
Revises: 0129

Adds:

- on ``entity_concepts``: ``description``, ``curated_at`` with who curated it
  (``curated_origin``, ``curated_by_id``, the key and agent session it came
  through, ``curated_on_behalf_of_id``, ``curated_autonomous``),
  ``archived_at`` and ``updated_at``; existing concepts stay extracted
  (``curated_at`` NULL) and their ``updated_at`` is their ``created_at``;
- ``concept_terms`` (a concept's names: one primary per concept, a
  normalised term belongs to one concept of a project), with one primary term
  per existing concept, copied from its name;
- ``concept_mentions.match_count`` (1 for every existing mention).

Permissions: ``manage_glossary`` is granted to no role. Roles with ``*``
(Manager) hold it already; an administrator ticks it for other roles in
Administration > Roles.

The downgrade drops the terms and the new columns (concepts and mentions
stay) and removes ``manage_glossary`` from ``roles.permissions``.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0130"
down_revision = "0129"
branch_labels = None
depends_on = None

_PERMISSION = "manage_glossary"
_CURATED_FKS: tuple[tuple[str, str, type[sa.types.TypeEngine]], ...] = (
    ("curated_by_id", "users", sa.Integer),
    ("curated_via_api_key_id", "api_keys", sa.BigInteger),
    ("curated_agent_session_id", "agent_sessions", sa.Integer),
    ("curated_on_behalf_of_id", "users", sa.Integer),
)


def _concept_columns() -> None:
    op.add_column("entity_concepts", sa.Column("description", sa.Text(), nullable=True))
    op.add_column("entity_concepts", sa.Column("curated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("entity_concepts", sa.Column("curated_origin", sa.String(12), nullable=True))
    for column, target, type_ in _CURATED_FKS:
        op.add_column(
            "entity_concepts",
            sa.Column(column, type_(), sa.ForeignKey(f"{target}.id", ondelete="SET NULL"), nullable=True),
        )
        op.create_index(
            f"ix_entity_concepts_{column}",
            "entity_concepts",
            [column],
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.add_column(
        "entity_concepts",
        sa.Column("curated_autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("entity_concepts", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "entity_concepts",
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.execute("UPDATE entity_concepts SET updated_at = created_at")
    op.create_check_constraint(
        "ck_entity_concepts_curated_origin",
        "entity_concepts",
        "curated_origin IS NULL OR curated_origin IN ('person', 'agent', 'unknown')",
    )


def _create_terms() -> None:
    op.create_table(
        "concept_terms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("concept_id", sa.Integer(), sa.ForeignKey("entity_concepts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("term", sa.String(200), nullable=False),
        sa.Column("normalized", sa.String(200), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("match_case", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("uq_concept_terms_project_normalized", "concept_terms", ["project_id", "normalized"], unique=True)
    op.create_index(
        "uq_concept_terms_primary", "concept_terms", ["concept_id"], unique=True, postgresql_where=sa.text("is_primary")
    )
    op.create_index("ix_concept_terms_concept_id", "concept_terms", ["concept_id"])
    op.create_index(
        "ix_concept_terms_created_by_id",
        "concept_terms",
        ["created_by_id"],
        postgresql_where=sa.text("created_by_id IS NOT NULL"),
    )
    op.execute(
        "INSERT INTO concept_terms (concept_id, project_id, term, normalized, is_primary, created_at)"
        " SELECT id, project_id, name, normalized, true, created_at FROM entity_concepts"
    )


def upgrade() -> None:
    _concept_columns()
    _create_terms()
    op.add_column(
        "concept_mentions", sa.Column("match_count", sa.Integer(), nullable=False, server_default=sa.text("1"))
    )


def downgrade() -> None:
    op.drop_column("concept_mentions", "match_count")
    op.drop_table("concept_terms")
    op.drop_constraint("ck_entity_concepts_curated_origin", "entity_concepts", type_="check")
    for column, _target, _type in _CURATED_FKS:
        op.drop_index(f"ix_entity_concepts_{column}", table_name="entity_concepts")
    for column in (
        "updated_at",
        "archived_at",
        "curated_autonomous",
        *(column for column, _target, _type in _CURATED_FKS),
        "curated_origin",
        "curated_at",
        "description",
    ):
        op.drop_column("entity_concepts", column)
    op.execute(
        sa.text("UPDATE roles SET permissions = permissions - CAST(:permission AS text)").bindparams(
            permission=_PERMISSION
        )
    )
