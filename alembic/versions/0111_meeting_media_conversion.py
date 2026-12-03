"""Meeting media conversion: the audio-only Opus copy of a recording, its state, and the original's purge.

Create Date: 2026-12-03
Revision ID: 0111
Revises: 0110

Adds five nullable columns to ``meetings`` (``specivo.services.meeting_media_convert``):

- ``media_audio_attachment_id``: the converted copy (an attachment), with a
  partial index like the other optional foreign keys;
- ``media_conversion_status``: ``pending``, ``converting``, ``ready``,
  ``failed`` or ``unavailable``; null when the recording was not converted;
- ``media_conversion``: the conversion's state (attempts, when, why it failed);
- ``media_converted_at``: when the copy was stored (the original's purge
  delay counts from it);
- ``media_original_purged_at``: when the original upload was deleted.

Existing recordings keep a null status. Conversion is on by default, so the
worker's hourly ``sweep_media_conversions`` converts them in batches; nothing
has to be run by hand. The downgrade deletes no file: a meeting whose original
was already purged gets its converted copy as its recording (probed again);
the attachment rows of other copies are deleted, leaving their ``.ogg`` files
in ``attachments/meeting-media/``; then the columns go.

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

_STATUSES = ("pending", "converting", "ready", "failed", "unavailable")
_CHECK = "ck_meetings_media_conversion_status"
_INDEX = "ix_meetings_media_audio_attachment_id"


def upgrade() -> None:
    op.add_column(
        "meetings",
        sa.Column(
            "media_audio_attachment_id",
            sa.Integer(),
            sa.ForeignKey("attachments.id", ondelete="SET NULL", name="meetings_media_audio_attachment_id_fkey"),
            nullable=True,
        ),
    )
    op.add_column("meetings", sa.Column("media_conversion_status", sa.String(12), nullable=True))
    op.add_column("meetings", sa.Column("media_conversion", JSONB(), nullable=True))
    op.add_column("meetings", sa.Column("media_converted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("meetings", sa.Column("media_original_purged_at", sa.DateTime(timezone=True), nullable=True))
    values = ", ".join(f"'{v}'" for v in _STATUSES)
    op.create_check_constraint(
        _CHECK, "meetings", f"media_conversion_status IS NULL OR media_conversion_status IN ({values})"
    )
    op.create_index(
        _INDEX,
        "meetings",
        ["media_audio_attachment_id"],
        postgresql_where=sa.text("media_audio_attachment_id IS NOT NULL"),
    )


def downgrade() -> None:
    # A purged recording keeps its copy as its recording, probed again (the metadata was the upload's).
    op.execute(
        "UPDATE meetings SET media_attachment_id = media_audio_attachment_id, media_probe_status = 'pending', "
        "media_duration_ms = NULL, media_playable = NULL, media_probe = '{\"attempts\": 0}'::jsonb "
        "WHERE media_attachment_id IS NULL AND media_audio_attachment_id IS NOT NULL"
    )
    # Other copies would be rows nothing refers to: they go (their files stay on disk, see the upgrade notes).
    op.execute(
        "DELETE FROM attachments WHERE id IN (SELECT media_audio_attachment_id FROM meetings "
        "WHERE media_audio_attachment_id IS NOT NULL AND media_attachment_id <> media_audio_attachment_id)"
    )
    op.drop_index(_INDEX, table_name="meetings")
    op.drop_constraint(_CHECK, "meetings", type_="check")
    for column in (
        "media_original_purged_at",
        "media_converted_at",
        "media_conversion",
        "media_conversion_status",
        "media_audio_attachment_id",
    ):
        op.drop_column("meetings", column)
