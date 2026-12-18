"""Move hidden history rows into the month of the redaction that hid them.

Create Date: 2026-12-18
Revision ID: 0157
Revises: 0156

The passage history tables are partitioned by month of their UUID v7 ids
(wiki ``conversations-design-storage-and-scaling``). A redaction keeps the
original text of every revision row it hid in ``passage_revision_originals``,
a row keyed by the hidden revision's id that points at the redaction. Before
this version a redaction took the time of its passage, while the rows it hid
kept the times of the passages they were written for: a passage made by a
split across midnight at a month's end, or history written before such a
split, gave an original in one month pointing at a redaction in another.
Such a pair keeps the redaction's month in the default partition and refuses
the drop of either month (``specivo.core.partitioning.blocked_months``).

The code now writes every row of a redaction in one month
(``specivo.conversations.services.transcript_redaction``). This migration
repairs the rows an older version wrote: for each original whose revision is
in another month than its redaction, the original is set aside, the revision
gets a new id in the redaction's month (same ``seq``, so the history reads in
the same order) and the original comes back keyed by it. Nothing else points
at a hidden revision (a redaction points at its own ``redact`` row).

Real instances rarely hold any such row (a meeting crossing the end of a
month, split, then redacted); the statements touch only those. Each waits at
most ``lock_timeout`` for its locks. The downgrade leaves the rows where they
are: the older version reads them by key either way.
"""

from __future__ import annotations

import json
import os
import uuid

from sqlalchemy import text

from alembic import op

revision = "0157"
down_revision = "0156"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "10s"


def _month(col: str) -> str:
    """The UTC month of the UUID v7 in *col* (its first 48 bits are Unix milliseconds)."""
    millis = f"('x' || substr(replace({col}::text, '-', ''), 1, 12))::bit(48)::bigint"
    return f"date_trunc('month', to_timestamp({millis} / 1000.0) AT TIME ZONE 'UTC')"


def _uuid7_like(model: uuid.UUID) -> uuid.UUID:
    """A new UUID v7 with the millisecond time of *model* (so the same month partition)."""
    ms = int.from_bytes(model.bytes[:6], "big")
    rand = bytearray(os.urandom(10))
    rand[0] = 0x70 | (rand[0] & 0x0F)  # version 7
    rand[2] = 0x80 | (rand[2] & 0x3F)  # RFC 4122 variant
    return uuid.UUID(bytes=ms.to_bytes(6, "big") + bytes(rand))


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    rows = bind.execute(
        text(
            "SELECT o.kind, o.revision_id, o.redaction_id FROM conv.passage_revision_originals o "  # noqa: S608
            f"WHERE {_month('o.revision_id')} <> {_month('o.redaction_id')}"
        )
    ).all()
    for kind, revision_id, redaction_id in rows:
        new_id = _uuid7_like(redaction_id)
        params = {"kind": kind, "old": revision_id, "new": new_id}
        original = bind.execute(
            text(
                "DELETE FROM conv.passage_revision_originals WHERE kind = :kind AND revision_id = :old "
                "RETURNING conversation_id, redaction_id, old_text, new_text, details"
            ),
            params,
        ).one()
        bind.execute(
            text("UPDATE conv.passage_revisions SET id = :new WHERE kind = :kind AND id = :old"),
            params,
        )
        bind.execute(
            text(
                "INSERT INTO conv.passage_revision_originals "
                "(kind, revision_id, conversation_id, redaction_id, old_text, new_text, details) "
                "VALUES (:kind, :new, :conversation_id, :redaction_id, :old_text, :new_text, CAST(:details AS jsonb))"
            ),
            {**params, **original._mapping, "details": _json(original.details)},
        )


def _json(value: object) -> str | None:
    return None if value is None else json.dumps(value)


def downgrade() -> None:
    """Nothing to undo: the moved rows are read by key in either version."""
