"""Series speaker memory: keep the label as first heard next to the normalised key.

Create Date: 2026-12-23
Revision ID: 0201
Revises: 0200

``meeting_series_speakers.display_label`` holds a remembered speaker label as
it was written the first time a person mapped it by hand (``Alex Kim``), next
to ``label_normalized`` (``alex kim``), which stays the key every match uses.
The series page, REST and MCP show ``display_label``.

Upgrade: the column is added and every existing row gets its normalised label
(lower case). The original case of those rows cannot be recovered; a label
forgotten and mapped again, or a new label, keeps the form it was first heard
in. Nothing needs to be run after it.

Downgrade: the column is dropped; matching never read it.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0201"
down_revision = "0200"
branch_labels = None
depends_on = None

_TABLE = "meeting_series_speakers"
#: The same bound as ``label_normalized`` (``specivo.models.meeting_series.LABEL_MAX``), written out here.
_LABEL_MAX = 200


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("display_label", sa.String(_LABEL_MAX), nullable=True))
    op.execute(sa.text("UPDATE meeting_series_speakers SET display_label = label_normalized"))
    op.alter_column(_TABLE, "display_label", nullable=False)


def downgrade() -> None:
    op.drop_column(_TABLE, "display_label")
