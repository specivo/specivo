"""Meeting proposals: a summary, decisions, action items and links proposed by an agent or a model.

Create Date: 2026-12-23
Revision ID: 0202
Revises: 0201

Adds:

- ``meeting_proposals``: the meeting (``ON DELETE CASCADE``), the ``kind``
  (``summary``, ``decision``, ``action_item``, ``link``), the cleaned
  ``payload``, the cited ``passage_numbers`` and an optional ``quote``, the
  ``status`` (``proposed``, ``accepted``, ``rejected``), who proposed it
  (``origin`` ``agent`` or ``llm``, ``origin_detail``, the user, key, agent
  session, the person acted for or ``proposed_autonomous``), who decided it
  (user, key, person acted for, time, ``decided_channel_unknown``), the
  payload accepted after edits, and the object an accept made
  (``result_decision_id``, ``result_issue_id``, ``result_action_item_id``,
  ``result_passage_link_id``, each ``ON DELETE SET NULL``). Every nullable
  foreign key has a partial index.
- ``meetings.summary_origin``, ``summary_by_id``, ``summary_on_behalf_of_id``
  and ``summary_confirmed_by_id``: who wrote the summary through an accepted
  proposal (all null for every existing meeting: their summaries were never
  written by a proposal).

Upgrade changes no existing row. Downgrade drops the table (every proposal
goes; what accepting them created stays) and the four summary columns (the
summaries themselves stay).
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from alembic import op

revision = "0202"
down_revision = "0201"
branch_labels = None
depends_on = None

_TABLE = "meeting_proposals"
#: The lists of ``specivo.models.meeting_proposal`` and ``specivo.models.provenance``, written out here.
_KINDS = ("summary", "decision", "action_item", "link")
_STATUSES = ("proposed", "accepted", "rejected")
_PROPOSAL_ORIGINS = ("agent", "llm")
_ORIGINS = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
_QUOTE_MAX = 1000

_FKS: tuple[tuple[str, str, type[sa.types.TypeEngine]], ...] = (
    ("proposed_by_id", "users", sa.Integer),
    ("proposed_via_api_key_id", "api_keys", sa.BigInteger),
    ("proposed_agent_session_id", "agent_sessions", sa.Integer),
    ("proposed_on_behalf_of_id", "users", sa.Integer),
    ("decided_by_id", "users", sa.Integer),
    ("decided_via_api_key_id", "api_keys", sa.BigInteger),
    ("decided_on_behalf_of_id", "users", sa.Integer),
    ("result_decision_id", "decisions", sa.Integer),
    ("result_issue_id", "issues", sa.Integer),
    ("result_action_item_id", "meeting_action_items", sa.Integer),
    ("result_passage_link_id", "passage_links", sa.Integer),
)
_SUMMARY_USERS = ("summary_by_id", "summary_on_behalf_of_id", "summary_confirmed_by_id")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _partial_index(table: str, column: str) -> None:
    op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


def _proposals_up() -> None:
    fk_columns = [
        sa.Column(name, kind(), sa.ForeignKey(f"{target}.id", ondelete="SET NULL"), nullable=True)
        for name, target, kind in _FKS
    ]
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("passage_numbers", ARRAY(sa.Integer()), nullable=False),
        sa.Column("quote", sa.String(_QUOTE_MAX), nullable=True),
        sa.Column("status", sa.String(10), nullable=False, server_default=sa.text("'proposed'")),
        sa.Column("origin", sa.String(12), nullable=False),
        sa.Column("origin_detail", sa.String(64), nullable=True),
        sa.Column("proposed_autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_channel_unknown", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("decided_payload", JSONB(), nullable=True),
        sa.Column("numbers_unknown", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        *fk_columns,
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(_in("kind", _KINDS), name="ck_meeting_proposals_kind"),
        sa.CheckConstraint(_in("status", _STATUSES), name="ck_meeting_proposals_status"),
        sa.CheckConstraint(_in("origin", _PROPOSAL_ORIGINS), name="ck_meeting_proposals_origin"),
        sa.CheckConstraint("(status = 'proposed') = (decided_at IS NULL)", name="ck_meeting_proposals_decided"),
        sa.CheckConstraint("cardinality(passage_numbers) > 0", name="ck_meeting_proposals_passages"),
    )
    op.create_index("ix_meeting_proposals_meeting_id_status", _TABLE, ["meeting_id", "status", "id"])
    for name, _target, _kind in _FKS:
        _partial_index(_TABLE, name)


def _summary_up() -> None:
    op.add_column("meetings", sa.Column("summary_origin", sa.String(12), nullable=True))
    for name in _SUMMARY_USERS:
        op.add_column(
            "meetings", sa.Column(name, sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
        )
        _partial_index("meetings", name)
    op.create_check_constraint(
        "ck_meetings_summary_origin", "meetings", "summary_origin IS NULL OR " + _in("summary_origin", _ORIGINS)
    )


def upgrade() -> None:
    _proposals_up()
    _summary_up()


def downgrade() -> None:
    op.drop_constraint("ck_meetings_summary_origin", "meetings", type_="check")
    for name in reversed(_SUMMARY_USERS):
        op.drop_index(f"ix_meetings_{name}", table_name="meetings")
        op.drop_column("meetings", name)
    op.drop_column("meetings", "summary_origin")
    op.drop_table(_TABLE)
