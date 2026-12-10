"""Meeting media metadata: the probe status, duration, normalised probe data and playability of a recording.

Create Date: 2026-12-03
Revision ID: 0110
Revises: 0109

Adds four nullable columns to ``meetings``, filled by ffprobe after each upload
(``specivo.services.meeting_media_probe``):

- ``media_probe_status``: ``pending``, ``ok``, ``failed`` or ``unavailable``;
- ``media_duration_ms``: the recording's duration, not negative;
- ``media_probe``: a small normalised subset of ffprobe's output (JSONB);
- ``media_playable``: ``yes``, ``no`` or ``unknown``.

Meetings that already hold a recording get ``media_probe_status = 'pending'``.
The worker's hourly ``sweep_media_probes`` queues a probe for each of them, so
no command is needed after the upgrade. The downgrade drops the columns and
their constraints; the migration itself touches no recording. Probing may later
delete one ffprobe reports as unreadable (``services.meeting_media_probe``).

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0110"
down_revision = "0109"
branch_labels = None
depends_on = None

_STATUSES = ("pending", "ok", "failed", "unavailable")
_PLAYABLE = ("yes", "no", "unknown")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IS NULL OR {column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.add_column("meetings", sa.Column("media_probe_status", sa.String(12), nullable=True))
    op.add_column("meetings", sa.Column("media_duration_ms", sa.Integer(), nullable=True))
    op.add_column("meetings", sa.Column("media_probe", JSONB(), nullable=True))
    op.add_column("meetings", sa.Column("media_playable", sa.String(8), nullable=True))
    op.create_check_constraint("ck_meetings_media_probe_status", "meetings", _in("media_probe_status", _STATUSES))
    op.create_check_constraint("ck_meetings_media_playable", "meetings", _in("media_playable", _PLAYABLE))
    op.create_check_constraint(
        "ck_meetings_media_duration", "meetings", "media_duration_ms IS NULL OR media_duration_ms >= 0"
    )
    op.execute("UPDATE meetings SET media_probe_status = 'pending' WHERE media_attachment_id IS NOT NULL")


def downgrade() -> None:
    for name in ("ck_meetings_media_duration", "ck_meetings_media_playable", "ck_meetings_media_probe_status"):
        op.drop_constraint(name, "meetings", type_="check")
    for column in ("media_playable", "media_probe", "media_duration_ms", "media_probe_status"):
        op.drop_column("meetings", column)
