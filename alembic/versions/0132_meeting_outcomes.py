"""Meeting outcomes: decisions and action items from passages, glossary mentions in passages.

Create Date: 2026-12-09
Revision ID: 0132
Revises: 0131

Adds:

- ``decisions.source_meeting_id`` (``meetings``, ``ON DELETE SET NULL``) and
  ``decisions.source_passage_id`` (a passage of schema ``conv``, no foreign
  key), each with a partial index; ``ck_decisions_one_source`` becomes: at
  most one of the issue, comment, page and meeting sources, and a passage
  only with no issue, comment or page source (its meeting is its home);
- ``concept_mentions.source_meeting_id`` (``ON DELETE CASCADE``) and
  ``concept_mentions.source_passage_id`` (no foreign key), each with a
  partial index; ``ck_concept_mentions_one_source`` becomes: exactly one of
  the issue, the page and the passage, and the passage always with its
  meeting; ``uq_concept_mentions_concept_source`` gains the passage;
- ``meeting_action_items`` (the meeting, ``ON DELETE CASCADE``; the project;
  the text; a user or external assignee; a due day; the source passage; the
  issue made from it, ``ON DELETE SET NULL``; ``status`` ``open``, ``done``
  or ``dropped``; timestamps and the provenance columns);
- ``knowledge_finding_dismissals.subject_action_item_id``
  (``ON DELETE CASCADE``) with its unique index per rule;
  ``ck_knowledge_finding_dismissals_one_subject`` counts it.

Existing decisions, mentions and dismissals keep every row: each rewritten
check holds for them as they are (none has the new columns set).

The downgrade removes what only the new columns can hold: the mentions of
passages are deleted, the meeting and passage sources of decisions are
cleared (the decisions stay, without a source), the dismissals of action
items are deleted; then the old checks and index come back and the columns
and the table go.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0132"
down_revision = "0131"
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

_DECISION_CHECK_OLD = "num_nonnulls(source_issue_id, source_journal_id, source_wiki_page_id) <= 1"
_DECISION_CHECK_NEW = (
    "num_nonnulls(source_issue_id, source_journal_id, source_wiki_page_id, source_meeting_id) <= 1 AND "
    "(source_passage_id IS NULL OR num_nonnulls(source_issue_id, source_journal_id, source_wiki_page_id) = 0)"
)
_MENTION_CHECK_OLD = "(source_issue_id IS NOT NULL)::int + (source_wiki_page_id IS NOT NULL)::int = 1"
_MENTION_CHECK_NEW = (
    "num_nonnulls(source_issue_id, source_wiki_page_id, source_passage_id) = 1 AND "
    "(source_passage_id IS NULL) = (source_meeting_id IS NULL)"
)
_MENTION_UNIQUE = "uq_concept_mentions_concept_source"

_DISMISSALS = "knowledge_finding_dismissals"
_SUBJECTS_OLD = ("subject_issue_id", "subject_wiki_page_id", "subject_decision_id")
_SUBJECTS_NEW = (*_SUBJECTS_OLD, "subject_action_item_id")

_ITEMS = "meeting_action_items"
_ITEM_OPTIONAL = ("assignee_user_id", "assignee_external_id", "issue_id", "source_passage_id")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _partial_index(table: str, column: str) -> None:
    op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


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


def _decisions_up() -> None:
    op.add_column(
        "decisions",
        sa.Column("source_meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("decisions", sa.Column("source_passage_id", UUID(), nullable=True))
    _partial_index("decisions", "source_meeting_id")
    _partial_index("decisions", "source_passage_id")
    op.drop_constraint("ck_decisions_one_source", "decisions", type_="check")
    op.create_check_constraint("ck_decisions_one_source", "decisions", _DECISION_CHECK_NEW)


def _mentions_up() -> None:
    op.add_column(
        "concept_mentions",
        sa.Column("source_meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=True),
    )
    op.add_column("concept_mentions", sa.Column("source_passage_id", UUID(), nullable=True))
    _partial_index("concept_mentions", "source_meeting_id")
    _partial_index("concept_mentions", "source_passage_id")
    op.drop_constraint("ck_concept_mentions_one_source", "concept_mentions", type_="check")
    op.create_check_constraint("ck_concept_mentions_one_source", "concept_mentions", _MENTION_CHECK_NEW)
    op.drop_index(_MENTION_UNIQUE, table_name="concept_mentions")
    op.create_index(
        _MENTION_UNIQUE,
        "concept_mentions",
        ["concept_id", "source_issue_id", "source_wiki_page_id", "source_passage_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )


def _action_items_up() -> None:
    op.create_table(
        _ITEMS,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("text", sa.String(1000), nullable=False),
        sa.Column("assignee_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "assignee_external_id",
            sa.Integer(),
            sa.ForeignKey("external_participants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("source_passage_id", UUID(), nullable=True),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(8), nullable=False, server_default=sa.text("'open'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.CheckConstraint(_in("status", ("open", "done", "dropped")), name="ck_meeting_action_items_status"),
        sa.CheckConstraint(
            "num_nonnulls(assignee_user_id, assignee_external_id) <= 1", name="ck_meeting_action_items_one_assignee"
        ),
        sa.CheckConstraint("length(btrim(text)) > 0", name="ck_meeting_action_items_text"),
        sa.CheckConstraint(_in("origin", _ORIGINS), name="ck_meeting_action_items_origin"),
    )
    op.create_index("ix_meeting_action_items_meeting_id", _ITEMS, ["meeting_id", "id"])
    op.create_index("ix_meeting_action_items_project_id_status", _ITEMS, ["project_id", "status"])
    for column in _ITEM_OPTIONAL:
        _partial_index(_ITEMS, column)
    for column, _target in _PROVENANCE_FKS:
        _partial_index(_ITEMS, column)


def _dismissals_up() -> None:
    op.add_column(
        _DISMISSALS,
        sa.Column(
            "subject_action_item_id",
            sa.Integer(),
            sa.ForeignKey(f"{_ITEMS}.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index(
        f"uq_{_DISMISSALS}_subject_action_item_id_rule",
        _DISMISSALS,
        ["subject_action_item_id", "rule"],
        unique=True,
        postgresql_where=sa.text("subject_action_item_id IS NOT NULL"),
    )
    op.drop_constraint(f"ck_{_DISMISSALS}_one_subject", _DISMISSALS, type_="check")
    op.create_check_constraint(
        f"ck_{_DISMISSALS}_one_subject", _DISMISSALS, f"num_nonnulls({', '.join(_SUBJECTS_NEW)}) = 1"
    )


def upgrade() -> None:
    _decisions_up()
    _mentions_up()
    _action_items_up()
    _dismissals_up()


def downgrade() -> None:
    op.execute(f"DELETE FROM {_DISMISSALS} WHERE subject_action_item_id IS NOT NULL")
    op.drop_constraint(f"ck_{_DISMISSALS}_one_subject", _DISMISSALS, type_="check")
    op.create_check_constraint(
        f"ck_{_DISMISSALS}_one_subject", _DISMISSALS, f"num_nonnulls({', '.join(_SUBJECTS_OLD)}) = 1"
    )
    op.drop_index(f"uq_{_DISMISSALS}_subject_action_item_id_rule", table_name=_DISMISSALS)
    op.drop_column(_DISMISSALS, "subject_action_item_id")

    op.drop_table(_ITEMS)

    op.execute("DELETE FROM concept_mentions WHERE source_passage_id IS NOT NULL")
    op.drop_index(_MENTION_UNIQUE, table_name="concept_mentions")
    op.create_index(
        _MENTION_UNIQUE,
        "concept_mentions",
        ["concept_id", "source_issue_id", "source_wiki_page_id"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint("ck_concept_mentions_one_source", "concept_mentions", type_="check")
    op.create_check_constraint("ck_concept_mentions_one_source", "concept_mentions", _MENTION_CHECK_OLD)
    op.drop_index("ix_concept_mentions_source_passage_id", table_name="concept_mentions")
    op.drop_index("ix_concept_mentions_source_meeting_id", table_name="concept_mentions")
    op.drop_column("concept_mentions", "source_passage_id")
    op.drop_column("concept_mentions", "source_meeting_id")

    op.execute(
        "UPDATE decisions SET source_meeting_id = NULL, source_passage_id = NULL "
        "WHERE source_meeting_id IS NOT NULL OR source_passage_id IS NOT NULL"
    )
    op.drop_constraint("ck_decisions_one_source", "decisions", type_="check")
    op.create_check_constraint("ck_decisions_one_source", "decisions", _DECISION_CHECK_OLD)
    op.drop_index("ix_decisions_source_passage_id", table_name="decisions")
    op.drop_index("ix_decisions_source_meeting_id", table_name="decisions")
    op.drop_column("decisions", "source_passage_id")
    op.drop_column("decisions", "source_meeting_id")
