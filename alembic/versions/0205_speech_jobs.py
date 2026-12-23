"""Speech jobs: a meeting's recording transcribed or converted by the speech service, and what came back.

Create Date: 2026-12-23
Revision ID: 0205
Revises: 0204

Adds:

- ``speech_jobs``: the project and meeting (``ON DELETE CASCADE``), the
  ``kind`` (``transcribe``, ``convert``, ``redact``), the ``status``
  (``queued``, ``running``, ``succeeded``, ``failed``, ``cancelled``), the
  random ``client_ref``, the recording sent (``attachment_id``, ``ON DELETE
  SET NULL``, its size and duration), the options sent, how the result comes
  back (``delivery``, ``delivery_note``), the service's ids, the error,
  warnings and models, the ``result`` (``imported``, ``pending``,
  ``expired``, ``stored``, ``discarded``), a pending import's transcript and
  expiry, the clean-up state at the service with its deletion receipt ids,
  and the provenance columns (who asked, through which key, for whom). At
  most one open job per meeting and kind (a partial unique index).
- ``meetings.media_original_attachment_id`` (``ON DELETE SET NULL``, a
  partial index): the original recording kept next to a playback copy.

The project setting ``speech`` lives in ``projects.settings`` (JSON): no
column. Upgrade changes no existing row. Downgrade drops the table (every
job record and every transcript waiting for an import goes) and the column;
a kept original's attachment row and file stay, as a plain attachment of the
meeting that no route serves.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0205"
down_revision = "0204"
branch_labels = None
depends_on = None

_TABLE = "speech_jobs"
#: The lists of ``specivo.models.speech_job`` and ``specivo.models.provenance``, written out here.
_KINDS = ("transcribe", "convert", "redact")
_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
_RESULTS = ("imported", "pending", "expired", "stored", "discarded")
_CLEANUP = ("pending", "done", "failed")
_DELIVERIES = ("webhook", "poll")
_ORIGINS = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
_OPEN = "status IN ('queued', 'running')"

_PROVENANCE_FKS: tuple[tuple[str, str, type[sa.types.TypeEngine]], ...] = (
    ("created_by_id", "users", sa.Integer),
    ("created_via_api_key_id", "api_keys", sa.BigInteger),
    ("created_agent_session_id", "agent_sessions", sa.Integer),
    ("created_on_behalf_of_id", "users", sa.Integer),
    ("confirmed_by_id", "users", sa.Integer),
    ("confirmed_via_api_key_id", "api_keys", sa.BigInteger),
    ("confirmed_on_behalf_of_id", "users", sa.Integer),
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _partial_index(table: str, column: str) -> None:
    op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


def _provenance_columns() -> list[sa.Column]:
    fks = [
        sa.Column(name, kind(), sa.ForeignKey(f"{target}.id", ondelete="SET NULL"), nullable=True)
        for name, target, kind in _PROVENANCE_FKS
    ]
    return [
        sa.Column("origin", sa.String(12), nullable=False, server_default=sa.text("'unknown'")),
        sa.Column("origin_detail", sa.String(64), nullable=True),
        sa.Column("created_autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_channel_unknown", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        *fks,
    ]


def _jobs_up() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default=sa.text("'queued'")),
        sa.Column("client_ref", sa.String(64), nullable=False),
        sa.Column(
            "attachment_id", sa.Integer(), sa.ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("media_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("media_duration_ms", sa.Integer(), nullable=True),
        sa.Column("options", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("delivery", sa.String(8), nullable=False, server_default=sa.text("'poll'")),
        sa.Column("delivery_note", sa.String(32), nullable=True),
        sa.Column("submitted_via_key", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("automatic", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("confirmed_restricted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("service_file_id", sa.String(100), nullable=True),
        sa.Column("service_job_id", sa.String(100), nullable=True),
        sa.Column("transcript_id", sa.String(100), nullable=True),
        sa.Column("output_file_id", sa.String(100), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(300), nullable=True),
        sa.Column("warnings", JSONB(), nullable=True),
        sa.Column("models", JSONB(), nullable=True),
        sa.Column("result", sa.String(10), nullable=True),
        sa.Column("pending_content", sa.LargeBinary(), nullable=True),
        sa.Column("pending_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cleanup_status", sa.String(8), nullable=True),
        sa.Column("cleanup_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("deletion_receipts", JSONB(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_send_at", sa.DateTime(timezone=True), nullable=True),
        *_provenance_columns(),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(_in("kind", _KINDS), name="ck_speech_jobs_kind"),
        sa.CheckConstraint(_in("status", _STATUSES), name="ck_speech_jobs_status"),
        sa.CheckConstraint("result IS NULL OR " + _in("result", _RESULTS), name="ck_speech_jobs_result"),
        sa.CheckConstraint(
            "cleanup_status IS NULL OR " + _in("cleanup_status", _CLEANUP), name="ck_speech_jobs_cleanup_status"
        ),
        sa.CheckConstraint(_in("delivery", _DELIVERIES), name="ck_speech_jobs_delivery"),
        sa.CheckConstraint(
            "(result IS NOT DISTINCT FROM 'pending') = (pending_content IS NOT NULL AND pending_expires_at IS NOT NULL)",
            name="ck_speech_jobs_pending",
        ),
        sa.CheckConstraint(_in("origin", _ORIGINS), name="ck_speech_jobs_origin"),
    )
    op.create_index("uq_speech_jobs_client_ref", _TABLE, ["client_ref"], unique=True)
    op.create_index(
        "uq_speech_jobs_service_job_id",
        _TABLE,
        ["service_job_id"],
        unique=True,
        postgresql_where=sa.text("service_job_id IS NOT NULL"),
    )
    op.create_index(
        "uq_speech_jobs_open_per_kind", _TABLE, ["meeting_id", "kind"], unique=True, postgresql_where=sa.text(_OPEN)
    )
    op.create_index("ix_speech_jobs_meeting_id", _TABLE, ["meeting_id", "id"])
    op.create_index("ix_speech_jobs_project_id", _TABLE, ["project_id", "id"])
    op.create_index("ix_speech_jobs_open", _TABLE, ["submitted_at"], postgresql_where=sa.text(_OPEN))
    _partial_index(_TABLE, "pending_expires_at")
    op.create_index(
        "ix_speech_jobs_cleanup",
        _TABLE,
        ["finished_at"],
        postgresql_where=sa.text("cleanup_status IN ('pending', 'failed')"),
    )
    _partial_index(_TABLE, "attachment_id")
    for name, _target, _kind in _PROVENANCE_FKS:
        _partial_index(_TABLE, name)


def upgrade() -> None:
    _jobs_up()
    op.add_column(
        "meetings",
        sa.Column(
            "media_original_attachment_id",
            sa.Integer(),
            sa.ForeignKey("attachments.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    _partial_index("meetings", "media_original_attachment_id")


def downgrade() -> None:
    op.drop_index("ix_meetings_media_original_attachment_id", table_name="meetings")
    op.drop_column("meetings", "media_original_attachment_id")
    op.drop_table(_TABLE)
