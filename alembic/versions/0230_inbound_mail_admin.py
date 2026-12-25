"""Incoming mail administration: per-source storage share and header trust, reply tombstones, health alerts.

- ``mail_sources.storage_share_mb``: the raw mail one source may keep; NULL is
  an equal share of ``MAIL_IN_STORAGE_QUOTA_MB`` among the active sources.
- ``mail_sources.trust_auth_results``: whether ``Authentication-Results``
  headers are read on mail from this source. Existing IMAP sources get it on
  (the operator's own receiving server adds the header), HTTP sources off
  (a holder of the source secret could write one).
- ``inbound_messages.trust_auth_results``: that choice, taken when the message
  arrived, so the pipeline never reads it from a source that changed or was
  deleted since. Rows already waiting take their source's value; a row
  without a source is not trusted.
- ``inbound_reply_tombstones``: the replay record of a reply whose message row
  the log retention deleted while its reply address may still be valid.
- ``inbound_mail_alerts``: when an administrator alert was last sent, so each
  incident is notified once.
"""

import sqlalchemy as sa

from alembic import op

revision = "0230"
down_revision = "0228"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("mail_sources", sa.Column("storage_share_mb", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_mail_sources_storage_share_mb",
        "mail_sources",
        "storage_share_mb IS NULL OR storage_share_mb >= 0",
    )
    op.add_column(
        "mail_sources",
        sa.Column("trust_auth_results", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute("UPDATE mail_sources SET trust_auth_results = true WHERE kind = 'imap'")
    op.add_column(
        "inbound_messages",
        sa.Column("trust_auth_results", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute(
        "UPDATE inbound_messages AS m SET trust_auth_results = true FROM mail_sources AS s "
        "WHERE s.id = m.source_id AND s.trust_auth_results AND m.status IN ('received', 'processing', 'failed')"
    )

    op.create_table(
        "inbound_reply_tombstones",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("handler", sa.String(40), nullable=False),
        sa.Column(
            "sender_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.String(64), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "handler", "sender_user_id", "dedupe_key", name="uq_inbound_reply_tombstones_handler_sender_key"
        ),
    )
    op.create_index("ix_inbound_reply_tombstones_processed_at", "inbound_reply_tombstones", ["processed_at"])

    op.create_table(
        "inbound_mail_alerts",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("inbound_mail_alerts")
    op.drop_index("ix_inbound_reply_tombstones_processed_at", table_name="inbound_reply_tombstones")
    op.drop_table("inbound_reply_tombstones")
    op.drop_column("inbound_messages", "trust_auth_results")
    op.drop_column("mail_sources", "trust_auth_results")
    op.drop_constraint("ck_mail_sources_storage_share_mb", "mail_sources", type_="check")
    op.drop_column("mail_sources", "storage_share_mb")
