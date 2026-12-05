"""The decision log: decisions, their deciders and links, and the ``manage_decisions`` permission.

Create Date: 2026-12-05
Revision ID: 0126
Revises: 0125

Adds:

- ``projects.decision_sequence``, the counter of decision numbers (never reused);
- ``decisions`` (numbered per project; at most one source of an issue, a
  journal entry or a wiki page, ``ck_decisions_one_source``; the decision
  that superseded it; the provenance columns of link provenance, 0103);
- ``decision_deciders`` (a user or a free-text name, exactly one);
- ``decision_links`` (``implemented_by``, ``documented_in`` or ``relates`` to
  one issue or one wiki page, once per decision, type and target; provenance).

Permissions: ``manage_decisions`` is granted to no role. Roles with ``*``
(Manager) hold it already; an administrator ticks it for other roles in
Administration > Roles. Reading decisions needs ``view_issues`` or ``view_wiki``,
which roles have today.

The downgrade drops the tables and the column and removes ``manage_decisions``
from ``roles.permissions``.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0126"
down_revision = "0125"
branch_labels = None
depends_on = None

_ORIGINS = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
_PROVENANCE_FKS: tuple[tuple[str, str], ...] = (
    ("created_by_id", "users"),
    ("created_via_api_key_id", "api_keys"),
    ("created_agent_session_id", "agent_sessions"),
    ("created_on_behalf_of_id", "users"),
    ("confirmed_by_id", "users"),
    ("confirmed_via_api_key_id", "api_keys"),
    ("confirmed_on_behalf_of_id", "users"),
)
_KEY_TYPE = {"users": sa.Integer, "api_keys": sa.BigInteger, "agent_sessions": sa.Integer}
_SOURCES = ("source_issue_id", "source_journal_id", "source_wiki_page_id")
_PERMISSION = "manage_decisions"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _provenance_columns() -> list[sa.Column]:
    columns: list[sa.Column] = [
        sa.Column("origin", sa.String(12), nullable=False, server_default=sa.text("'unknown'")),
        sa.Column("origin_detail", sa.String(64), nullable=True),
    ]
    for column, target in _PROVENANCE_FKS:
        columns.append(
            sa.Column(column, _KEY_TYPE[target](), sa.ForeignKey(f"{target}.id", ondelete="SET NULL"), nullable=True)
        )
    columns += [
        sa.Column("created_autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_channel_unknown", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    ]
    return columns


def _provenance_indexes(table: str) -> None:
    op.create_check_constraint(f"ck_{table}_origin", table, _in("origin", _ORIGINS))
    for column, _target in _PROVENANCE_FKS:
        op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def _create_decisions() -> None:
    op.create_table(
        "decisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False, server_default=sa.text("'accepted'")),
        sa.Column("decided_on", sa.Date(), nullable=True),
        sa.Column("needs_implementation", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "superseded_by_id", sa.Integer(), sa.ForeignKey("decisions.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("source_issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "source_journal_id", sa.BigInteger(), sa.ForeignKey("journals.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "source_wiki_page_id", sa.Integer(), sa.ForeignKey("wiki_pages.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("lock_version", sa.Integer(), nullable=False),
        *_timestamps(),
        *_provenance_columns(),
        sa.UniqueConstraint("project_id", "number", name="uq_decisions_project_number"),
        sa.CheckConstraint("number > 0", name="ck_decisions_number"),
        sa.CheckConstraint(_in("status", ("proposed", "accepted", "superseded", "rejected")), name="ck_decisions_status"),
        sa.CheckConstraint(f"num_nonnulls({', '.join(_SOURCES)}) <= 1", name="ck_decisions_one_source"),
        sa.CheckConstraint("superseded_by_id IS NULL OR superseded_by_id <> id", name="ck_decisions_not_self"),
    )
    op.create_index("ix_decisions_author_id", "decisions", ["author_id"])
    for column in ("superseded_by_id", *_SOURCES):
        op.create_index(f"ix_decisions_{column}", "decisions", [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))
    _provenance_indexes("decisions")


def _create_deciders() -> None:
    op.create_table(
        "decision_deciders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("decision_id", sa.Integer(), sa.ForeignKey("decisions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("name", sa.String(200), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint("num_nonnulls(user_id, name) = 1", name="ck_decision_deciders_one_person"),
    )
    op.create_index(
        "uq_decision_deciders_decision_user",
        "decision_deciders",
        ["decision_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    op.create_index(
        "uq_decision_deciders_decision_name",
        "decision_deciders",
        ["decision_id", sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("name IS NOT NULL"),
    )
    op.create_index("ix_decision_deciders_decision_id_position", "decision_deciders", ["decision_id", "position"])
    op.create_index(
        "ix_decision_deciders_user_id", "decision_deciders", ["user_id"], postgresql_where=sa.text("user_id IS NOT NULL")
    )


def _create_links() -> None:
    op.create_table(
        "decision_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("decision_id", sa.Integer(), sa.ForeignKey("decisions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("link_type", sa.String(16), nullable=False),
        sa.Column("target_issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "target_wiki_page_id", sa.Integer(), sa.ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
        ),
        *_timestamps(),
        *_provenance_columns(),
        sa.CheckConstraint(
            _in("link_type", ("implemented_by", "documented_in", "relates")), name="ck_decision_links_link_type"
        ),
        sa.CheckConstraint(
            "num_nonnulls(target_issue_id, target_wiki_page_id) = 1", name="ck_decision_links_one_target"
        ),
    )
    op.create_index(
        "uq_decision_links_decision_type_target",
        "decision_links",
        ["decision_id", "link_type", "target_issue_id", "target_wiki_page_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    for column in ("target_issue_id", "target_wiki_page_id"):
        op.create_index(
            f"ix_decision_links_{column}", "decision_links", [column], postgresql_where=sa.text(f"{column} IS NOT NULL")
        )
    _provenance_indexes("decision_links")


def upgrade() -> None:
    op.add_column(
        "projects", sa.Column("decision_sequence", sa.Integer(), nullable=False, server_default=sa.text("0"))
    )
    _create_decisions()
    _create_deciders()
    _create_links()


def downgrade() -> None:
    op.drop_table("decision_links")
    op.drop_table("decision_deciders")
    op.drop_table("decisions")
    op.drop_column("projects", "decision_sequence")
    op.execute(
        sa.text("UPDATE roles SET permissions = permissions - CAST(:permission AS text)").bindparams(
            permission=_PERMISSION
        )
    )
