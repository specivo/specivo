"""Meeting passages: passages, meeting speakers, passage revisions, and the transcript columns of meetings.

Create Date: 2026-12-02
Revision ID: 0105
Revises: 0104

Adds:

- ``meetings.passage_sequence`` (the last passage number handed out; numbers
  are never reused within a meeting) and ``meetings.transcript_warning_counts``
  (the parser's warning counts by code);
- ``meeting_speakers``: one row per distinct speaker label of a meeting's
  transcript, mapped later to a user or an external participant;
- ``passages``: numbered, ordered passages with an optional speaker and
  times; the container column is ``meeting_id`` and
  ``ck_passages_one_container`` is written so a later container column
  extends it;
- ``passage_revisions``: one row per transcript change (import, edits,
  verify) with who did it, through which key and agent session, and on whose
  behalf.

No existing data changes: meetings start with ``passage_sequence = 0`` and no
transcript. The downgrade drops the three tables and the two columns, so
every imported transcript is lost; meetings whose ``transcript_status`` is
not ``none`` are set back to ``none`` (and unverified) because their
passages are gone.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0105"
down_revision = "0104"
branch_labels = None
depends_on = None

_MAPPED_BY = ("auto", "person", "series", "agent")
_ACTIONS = ("edit_text", "change_speaker", "split", "merge", "delete", "import", "verify", "unverify")
_SPEAKER_OPTIONAL_FKS = (
    "user_id",
    "external_participant_id",
    "mapped_by_id",
    "mapped_via_api_key_id",
    "mapped_on_behalf_of_id",
)
_REVISION_OPTIONAL_FKS = (
    "old_speaker_id",
    "new_speaker_id",
    "user_id",
    "api_key_id",
    "agent_session_id",
    "on_behalf_of_id",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _partial_indexes(table: str, columns: tuple[str, ...]) -> None:
    for column in columns:
        op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def _create_speakers() -> None:
    op.create_table(
        "meeting_speakers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("label", sa.String(200), nullable=False),
        sa.Column("label_normalized", sa.String(200), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "external_participant_id",
            sa.Integer(),
            sa.ForeignKey("external_participants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("mapped_by", sa.String(12), nullable=True),
        sa.Column("mapped_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "mapped_via_api_key_id", sa.BigInteger(), sa.ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "mapped_on_behalf_of_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        *_timestamps(),
        sa.UniqueConstraint("meeting_id", "label", name="uq_meeting_speakers_meeting_label"),
        sa.CheckConstraint(
            "num_nonnulls(user_id, external_participant_id) <= 1", name="ck_meeting_speakers_one_person"
        ),
        sa.CheckConstraint("mapped_by IS NULL OR " + _in("mapped_by", _MAPPED_BY), name="ck_meeting_speakers_mapped_by"),
    )
    op.create_index(
        "ix_meeting_speakers_meeting_normalized", "meeting_speakers", ["meeting_id", "label_normalized"]
    )
    _partial_indexes("meeting_speakers", _SPEAKER_OPTIONAL_FKS)


def _create_passages() -> None:
    op.create_table(
        "passages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "speaker_id", sa.Integer(), sa.ForeignKey("meeting_speakers.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("start_ms", sa.Integer(), nullable=True),
        sa.Column("end_ms", sa.Integer(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("lock_version", sa.Integer(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("num_nonnulls(meeting_id) = 1", name="ck_passages_one_container"),
        sa.CheckConstraint("end_ms IS NULL OR start_ms IS NULL OR end_ms >= start_ms", name="ck_passages_times"),
        sa.CheckConstraint("start_ms IS NULL OR start_ms >= 0", name="ck_passages_start"),
        sa.CheckConstraint("number > 0", name="ck_passages_number"),
        sa.CheckConstraint("position > 0", name="ck_passages_position"),
        sa.UniqueConstraint("meeting_id", "number", name="uq_passages_meeting_number"),
    )
    op.create_index("ix_passages_meeting_position", "passages", ["meeting_id", "position"])
    op.create_index("ix_passages_project_id", "passages", ["project_id"])
    op.create_index(
        "ix_passages_speaker_id", "passages", ["speaker_id"], postgresql_where=sa.text("speaker_id IS NOT NULL")
    )


def _create_revisions() -> None:
    op.create_table(
        "passage_revisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("passage_number", sa.Integer(), nullable=True),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("old_text", sa.Text(), nullable=True),
        sa.Column("new_text", sa.Text(), nullable=True),
        sa.Column(
            "old_speaker_id", sa.Integer(), sa.ForeignKey("meeting_speakers.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "new_speaker_id", sa.Integer(), sa.ForeignKey("meeting_speakers.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("details", JSONB(), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("api_key_id", sa.BigInteger(), sa.ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "agent_session_id", sa.Integer(), sa.ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("on_behalf_of_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_in("action", _ACTIONS), name="ck_passage_revisions_action"),
    )
    op.create_index("ix_passage_revisions_meeting_created", "passage_revisions", ["meeting_id", "created_at"])
    op.create_index(
        "ix_passage_revisions_meeting_number",
        "passage_revisions",
        ["meeting_id", "passage_number"],
        postgresql_where=sa.text("passage_number IS NOT NULL"),
    )
    _partial_indexes("passage_revisions", _REVISION_OPTIONAL_FKS)


def upgrade() -> None:
    op.add_column("meetings", sa.Column("passage_sequence", sa.Integer(), nullable=False, server_default=sa.text("0")))
    op.add_column("meetings", sa.Column("transcript_warning_counts", JSONB(), nullable=True))
    op.create_check_constraint("ck_meetings_passage_sequence", "meetings", "passage_sequence >= 0")
    _create_speakers()
    _create_passages()
    _create_revisions()


def downgrade() -> None:
    op.drop_table("passage_revisions")
    op.drop_table("passages")
    op.drop_table("meeting_speakers")
    op.execute(
        "UPDATE meetings SET transcript_status = 'none', verified_by_id = NULL, verified_at = NULL"
        " WHERE transcript_status <> 'none'"
    )
    op.drop_constraint("ck_meetings_passage_sequence", "meetings", type_="check")
    op.drop_column("meetings", "transcript_warning_counts")
    op.drop_column("meetings", "passage_sequence")
