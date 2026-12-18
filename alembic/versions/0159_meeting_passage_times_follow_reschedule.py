"""Set the passage times of meetings rescheduled before 0.19.0 to the meeting's start plus their offset.

Create Date: 2026-12-18
Revision ID: 0159
Revises: 0158

A passage's ``occurred_at`` is its meeting's start plus its offset
(``start_ms``; the start itself for a passage without one). From 0.19.0 a
reschedule moves them along; before, the times kept the old start. This
migration puts the times of every meeting right once, in two steps that
keep to the schema boundary: it reads the meetings' starts from core
(``public.meetings``), then updates ``conv.passages`` by conversation id,
the starts passed as parameters. Only rows whose time differs are written
(a meeting never rescheduled writes nothing). The ids, and so the month
partition of each row, stay as they are.

Batches of meetings keep each statement short. The downgrade leaves the
times: the older version reads them either way.
"""

from __future__ import annotations

from sqlalchemy import Connection, text

from alembic import op

revision = "0159"
down_revision = "0158"
branch_labels = None
depends_on = None

_BATCH = 500
_LOCK_TIMEOUT = "10s"

_UPDATE = text(
    "UPDATE conv.passages p"
    " SET occurred_at = m.starts_at + COALESCE(p.start_ms, 0) * interval '1 millisecond'"
    " FROM unnest(CAST(:ids AS bigint[]), CAST(:starts AS timestamptz[])) AS m(conversation_id, starts_at)"
    " WHERE p.kind = 'meeting' AND p.conversation_id = m.conversation_id"
    " AND p.occurred_at IS DISTINCT FROM m.starts_at + COALESCE(p.start_ms, 0) * interval '1 millisecond'"
)


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    backfill(bind)


def backfill(bind: Connection) -> int:
    """Put the passage times of every meeting right, batch by batch; how many passages changed."""
    after, changed = 0, 0
    while True:
        rows = bind.execute(
            text("SELECT id, conversation_id, starts_at FROM meetings WHERE id > :after ORDER BY id LIMIT :n"),
            {"after": after, "n": _BATCH},
        ).all()
        if not rows:
            return changed
        after = rows[-1][0]
        result = bind.execute(_UPDATE, {"ids": [r[1] for r in rows], "starts": [r[2] for r in rows]})
        changed += result.rowcount or 0


def downgrade() -> None:
    """Nothing to undo: the older version reads the times either way."""
