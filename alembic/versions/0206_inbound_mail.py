"""Inbound mail core: the mail sources and the inbound message log.

Create Date: 2026-12-25
Revision ID: 0206
Revises: 0205

Adds:

- ``mail_sources``: a configured way in for mail (``kind`` ``imap`` or
  ``http``), its name, switch, URL token (unique), ``secret_box`` secret,
  ``config`` and ``state`` (JSONB), poll health columns and who created it
  (``ON DELETE SET NULL``).
- ``inbound_messages``: one row per message received. The dedupe key
  ``message_id_hash`` (unique), the raw file's hash, size and name, the
  envelope, the ``From`` and subject as written, the classification, the
  parsed authentication results, the ``status`` (``received``,
  ``processing``, ``processed``, ``rejected``, ``ignored``, ``failed``), the
  machine codes ``reason``, ``handler`` and ``trust_level`` (format checked),
  what the message produced or targeted (user, project, issue, journal; all
  nullable, ``ON DELETE SET NULL``), the retry bookkeeping and timestamps.

Upgrade changes no existing row. Downgrade drops both tables: the message log
goes, and the raw files under ``MAIL_IN_STORAGE_DIR`` stay on disk (delete the
directory by hand if the feature is not coming back).
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0206"
down_revision = "0205"
branch_labels = None
depends_on = None

#: The lists of ``specivo.models.inbound_mail``, written out here.
_KINDS = ("imap", "http")
_STATUSES = ("received", "processing", "processed", "rejected", "ignored", "failed")
_CLASSES = ("normal", "loop", "bounce", "auto_reply", "list", "spam")
_CODE = "^[a-z][a-z0-9_]{0,39}$"
# Final ``failed`` rows (no next attempt) stay out: the index holds only what may still move.
_UNFINISHED = "status IN ('received', 'processing') OR (status = 'failed' AND next_attempt_at IS NOT NULL)"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _partial_index(table: str, column: str) -> None:
    op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    ]


def _sources_up() -> None:
    op.create_table(
        "mail_sources",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("token", sa.String(64), nullable=True),
        sa.Column("secret", sa.Text(), nullable=True),
        sa.Column("config", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("state", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(_in("kind", _KINDS), name="ck_mail_sources_kind"),
        sa.UniqueConstraint("token", name="uq_mail_sources_token"),
    )
    _partial_index("mail_sources", "created_by_id")


def _messages_up() -> None:
    fk = sa.ForeignKey
    op.create_table(
        "inbound_messages",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("source_id", sa.Integer(), fk("mail_sources.id", ondelete="SET NULL"), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("message_id_hash", sa.String(64), nullable=False),
        sa.Column("message_id", sa.Text(), nullable=True),
        sa.Column("raw_sha256", sa.String(64), nullable=False),
        sa.Column("raw_size", sa.Integer(), nullable=False),
        sa.Column("raw_path", sa.Text(), nullable=True),
        sa.Column("envelope_from", sa.String(320), nullable=True),
        sa.Column("envelope_to", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("from_address", sa.String(320), nullable=True),
        sa.Column("from_name", sa.String(255), nullable=True),
        sa.Column("subject", sa.String(255), nullable=True),
        sa.Column("classification", sa.String(20), nullable=True),
        sa.Column("auth_results", JSONB(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'received'")),
        sa.Column("reason", sa.String(40), nullable=True),
        sa.Column("handler", sa.String(40), nullable=True),
        sa.Column("trust_level", sa.String(40), nullable=True),
        sa.Column("sender_user_id", sa.Integer(), fk("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("project_id", sa.Integer(), fk("projects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("issue_id", sa.Integer(), fk("issues.id", ondelete="SET NULL"), nullable=True),
        sa.Column("journal_id", sa.BigInteger(), fk("journals.id", ondelete="SET NULL"), nullable=True),
        sa.Column("details", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.String(500), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notice_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("message_id_hash", name="uq_inbound_messages_message_id_hash"),
        sa.CheckConstraint(_in("status", _STATUSES), name="ck_inbound_messages_status"),
        sa.CheckConstraint(
            "classification IS NULL OR " + _in("classification", _CLASSES), name="ck_inbound_messages_classification"
        ),
        sa.CheckConstraint(f"reason IS NULL OR reason ~ '{_CODE}'", name="ck_inbound_messages_reason"),
        sa.CheckConstraint(f"handler IS NULL OR handler ~ '{_CODE}'", name="ck_inbound_messages_handler"),
        sa.CheckConstraint(f"trust_level IS NULL OR trust_level ~ '{_CODE}'", name="ck_inbound_messages_trust_level"),
        sa.CheckConstraint("attempts >= 0", name="ck_inbound_messages_attempts"),
        sa.CheckConstraint("raw_size >= 0", name="ck_inbound_messages_raw_size"),
    )
    op.create_index("ix_inbound_messages_received_at", "inbound_messages", ["received_at", "id"])
    op.create_index(
        "ix_inbound_messages_unfinished", "inbound_messages", ["received_at"], postgresql_where=sa.text(_UNFINISHED)
    )
    op.create_index("ix_inbound_messages_raw_sha256", "inbound_messages", ["raw_sha256"])
    op.create_index(
        "ix_inbound_messages_raw_kept",
        "inbound_messages",
        ["received_at"],
        postgresql_where=sa.text("raw_path IS NOT NULL"),
    )
    for column in ("source_id", "sender_user_id", "project_id", "issue_id", "journal_id"):
        _partial_index("inbound_messages", column)


def upgrade() -> None:
    _sources_up()
    _messages_up()


def downgrade() -> None:
    op.drop_table("inbound_messages")
    op.drop_table("mail_sources")
