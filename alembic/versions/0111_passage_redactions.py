"""Transcript redaction: the hidden text of passages and of their history, and the ``redact`` revision action.

Create Date: 2026-12-03
Revision ID: 0111
Revises: 0110

Adds ``redact`` to ``ck_passage_revisions_action`` and two tables
(``specivo.services.transcript_redaction``):

- ``passage_redactions``: one row per redaction, with the hidden span of the
  passage's text (``start``, ``end``, ``text``; none for a redaction of a
  passage's history only) and its ``redact`` revision row;
- ``passage_revision_originals``: the text columns of each revision row a
  redaction hid, as they were.

No existing row changes on upgrade; nothing needs to be run after it.

Downgrade: the older release cannot hide text from anyone, so it never gets
the hidden text back. The downgrade drops both tables, and with them the text
they hold, while passages and history keep the ``[redacted]`` placeholder: a
downgrade purges redacted text for good, administrators included. It deletes
the ``redact`` rows of the history, which the older constraint does not allow.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0111"
down_revision = "0110"
branch_labels = None
depends_on = None

_OLD_ACTIONS = ("edit_text", "change_speaker", "split", "merge", "delete", "import", "verify", "unverify")
_NEW_ACTIONS = (*_OLD_ACTIONS, "redact")
_SPAN_CHECK = (
    '(start IS NULL AND "end" IS NULL AND text IS NULL) OR '
    '(start IS NOT NULL AND "end" IS NOT NULL AND text IS NOT NULL AND start >= 0 AND "end" > start)'
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _actions(values: tuple[str, ...]) -> None:
    op.drop_constraint("ck_passage_revisions_action", "passage_revisions", type_="check")
    op.create_check_constraint("ck_passage_revisions_action", "passage_revisions", _in("action", values))


def upgrade() -> None:
    _actions(_NEW_ACTIONS)
    op.create_table(
        "passage_redactions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("passage_number", sa.Integer(), nullable=False),
        sa.Column(
            "revision_id", sa.Integer(), sa.ForeignKey("passage_revisions.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("start", sa.Integer(), nullable=True),
        sa.Column("end", sa.Integer(), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_SPAN_CHECK, name="ck_passage_redactions_span"),
    )
    op.create_index("ix_passage_redactions_meeting_id", "passage_redactions", ["meeting_id"])
    op.create_index("ix_passage_redactions_revision_id", "passage_redactions", ["revision_id"])
    op.create_table(
        "passage_revision_originals",
        sa.Column(
            "revision_id",
            sa.Integer(),
            sa.ForeignKey("passage_revisions.id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column(
            "redaction_id", sa.Integer(), sa.ForeignKey("passage_redactions.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("old_text", sa.Text(), nullable=True),
        sa.Column("new_text", sa.Text(), nullable=True),
        sa.Column("details", JSONB(), nullable=True),
    )
    op.create_index(
        "ix_passage_revision_originals_redaction_id", "passage_revision_originals", ["redaction_id"]
    )


def downgrade() -> None:
    op.drop_table("passage_revision_originals")
    op.drop_table("passage_redactions")
    op.execute("DELETE FROM passage_revisions WHERE action = 'redact'")
    _actions(_OLD_ACTIONS)
