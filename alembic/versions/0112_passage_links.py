"""Passage links: a passage, a range or a span linked to an issue or a wiki page, with provenance.

Create Date: 2026-12-03
Revision ID: 0112
Revises: 0111

Adds the table ``passage_links`` (``specivo.models.passage_link``,
``specivo.conversations.services.passage_link_service``) with the provenance columns of
link provenance (0103) plus ``rejected_at`` and ``rejected_by_id``.

No existing row changes on upgrade, and nothing needs to be run after it.
Links made by the issue-key rule appear for a meeting when its transcript is
next imported or edited (meetings and their transcripts are new in the same
release, so no earlier transcript waits for them).

Downgrade: drops the table and every passage link with it.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0112"
down_revision = "0111"
branch_labels = None
depends_on = None

_ORIGINS = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
_LINK_TYPES = ("discussed", "created_from", "action_for")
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
_SPAN_CHECK = (
    "(span_start IS NULL AND span_end IS NULL) OR "
    "(span_start IS NOT NULL AND span_end IS NOT NULL AND span_start >= 0 AND span_end > span_start"
    " AND end_passage_id IS NULL)"
)
_RANGE_CHECK = (
    "(end_passage_id IS NULL AND end_passage_number IS NULL) OR "
    "(end_passage_id IS NOT NULL AND end_passage_number IS NOT NULL AND end_passage_id <> passage_id)"
)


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


def _partial_index(name: str, columns: list[str], where: str, *, unique: bool = False) -> None:
    op.create_index(name, "passage_links", columns, unique=unique, postgresql_where=sa.text(where))


def upgrade() -> None:
    op.create_table(
        "passage_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_id", sa.BigInteger(), nullable=False),
        sa.Column("passage_id", UUID(), nullable=False),
        sa.Column("passage_number", sa.Integer(), nullable=False),
        sa.Column("end_passage_id", UUID(), nullable=True),
        sa.Column("end_passage_number", sa.Integer(), nullable=True),
        sa.Column("span_start", sa.Integer(), nullable=True),
        sa.Column("span_end", sa.Integer(), nullable=True),
        sa.Column("link_type", sa.String(16), nullable=False),
        sa.Column("target_issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "target_wiki_page_id", sa.Integer(), sa.ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
        ),
        sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejected_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.CheckConstraint(_in("link_type", _LINK_TYPES), name="ck_passage_links_link_type"),
        sa.CheckConstraint(
            "num_nonnulls(target_issue_id, target_wiki_page_id) = 1", name="ck_passage_links_one_target"
        ),
        sa.CheckConstraint(_SPAN_CHECK, name="ck_passage_links_span"),
        sa.CheckConstraint(_RANGE_CHECK, name="ck_passage_links_range"),
        sa.CheckConstraint(_in("origin", _ORIGINS), name="ck_passage_links_origin"),
    )
    op.create_index("ix_passage_links_conversation_id", "passage_links", ["conversation_id"])
    op.create_index("ix_passage_links_passage_id", "passage_links", ["passage_id"])
    _partial_index("ix_passage_links_end_passage_id", ["end_passage_id"], "end_passage_id IS NOT NULL")
    for column, name in (("target_issue_id", "issue"), ("target_wiki_page_id", "wiki_page")):
        _partial_index(
            f"uq_passage_links_{name}", ["passage_id", "link_type", column], f"{column} IS NOT NULL", unique=True
        )
        _partial_index(f"ix_passage_links_{column}", [column], f"{column} IS NOT NULL")
    _partial_index("ix_passage_links_rejected_by_id", ["rejected_by_id"], "rejected_by_id IS NOT NULL")
    for column, _target in _PROVENANCE_FKS:
        _partial_index(f"ix_passage_links_{column}", [column], f"{column} IS NOT NULL")


def downgrade() -> None:
    op.drop_table("passage_links")
