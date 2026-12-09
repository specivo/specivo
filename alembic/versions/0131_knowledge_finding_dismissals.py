"""Dismissed findings of the knowledge health report.

Create Date: 2026-12-09
Revision ID: 0131
Revises: 0130

Adds ``knowledge_finding_dismissals``: the project, the rule, exactly one
subject (an issue, a wiki page or a decision; ``ON DELETE CASCADE``), the
fingerprint of the finding's facts when it was dismissed, who dismissed it
(``SET NULL`` when the user goes), an optional reason and when. One row per
subject and rule (a partial unique index per subject column).

Findings are computed on request; there is nothing to backfill. The
downgrade drops the table (the dismissals are lost: every finding shows
again).
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0131"
down_revision = "0130"
branch_labels = None
depends_on = None

_TABLE = "knowledge_finding_dismissals"
_SUBJECTS: tuple[tuple[str, str], ...] = (
    ("subject_issue_id", "issues"),
    ("subject_wiki_page_id", "wiki_pages"),
    ("subject_decision_id", "decisions"),
)


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule", sa.String(40), nullable=False),
        *(
            sa.Column(column, sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete="CASCADE"), nullable=True)
            for column, target in _SUBJECTS
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("dismissed_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reason", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            f"num_nonnulls({', '.join(column for column, _target in _SUBJECTS)}) = 1",
            name="ck_knowledge_finding_dismissals_one_subject",
        ),
    )
    for column, _target in _SUBJECTS:
        op.create_index(
            f"uq_{_TABLE}_{column}_rule",
            _TABLE,
            [column, "rule"],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.create_index(f"ix_{_TABLE}_project_id_rule", _TABLE, ["project_id", "rule"])
    op.create_index(f"ix_{_TABLE}_dismissed_by_id", _TABLE, ["dismissed_by_id"])


def downgrade() -> None:
    op.drop_table(_TABLE)
