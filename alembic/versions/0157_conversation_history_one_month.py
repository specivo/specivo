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
(``specivo.conversations.services.transcript_redaction``): the month of its
passage, or, for a redaction of the history alone (the passage is gone), the
newest month among the rows it hid. Never an older month than the passage's,
so retention cannot drop the redaction while its passage stays. This
migration applies the same rule to the rows an older version wrote. For each
redaction with a row outside its target month, every such row (a hidden
revision, the ``redact`` row, the redaction itself) gets a new id of that
month: a copy under the new id is inserted from the old row, the rows that
point at it are moved to the copy, and the old row is deleted. The text
never leaves the database; only ids pass through the statements. A moved
revision keeps its ``seq`` (the history reads in the same order); a moved
redaction's ``redact`` row gets the new ``redaction_id`` in its details.
Audit events written before keep the old ids.

Real instances rarely hold any such row (a meeting crossing the end of a
month, split, then redacted); the statements touch only those. Each waits at
most ``lock_timeout`` for its locks. The downgrade leaves the rows where they
are: the older version reads them by key either way.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0157"
down_revision = "0156"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "10s"


def _millis(col: str) -> str:
    """The Unix milliseconds of the UUID v7 in *col* (its first 48 bits)."""
    return f"('x' || substr(replace({col}::text, '-', ''), 1, 12))::bit(48)::bigint"


def _month(millis: str) -> str:
    """The UTC month of *millis*."""
    return f"date_trunc('month', to_timestamp(({millis}) / 1000.0) AT TIME ZONE 'UTC')"


#: A new UUID v7 carrying the milliseconds ``t.at`` (random bits from ``gen_random_uuid``, version 7).
_NEW_ID = "(lpad(to_hex(t.at), 12, '0') || '7' || substr(replace(gen_random_uuid()::text, '-', ''), 14, 19))::uuid"

#: Per redaction: the milliseconds of its target month (the passage's id, else its newest hidden row, else itself).
_TARGETS = f"""
CREATE TEMP TABLE conv_history_targets ON COMMIT DROP AS
SELECT r.kind, r.id AS redaction_id, r.revision_id AS redact_id,
       COALESCE(
           (SELECT max({_millis("p.id")}) FROM conv.passages p
             WHERE p.kind = r.kind AND p.conversation_id = r.conversation_id AND p.number = r.passage_number),
           (SELECT max({_millis("o.revision_id")}) FROM conv.passage_revision_originals o
             WHERE o.kind = r.kind AND o.redaction_id = r.id),
           {_millis("r.id")}
       ) AS at
  FROM conv.passage_redactions r
"""  # noqa: S608

#: The revisions to move (hidden rows and ``redact`` rows outside their target month), with new ids.
_REVISION_MOVES = f"""
CREATE TEMP TABLE conv_history_revision_moves ON COMMIT DROP AS
SELECT DISTINCT ON (kind, old_id) kind, old_id, new_id FROM (
    SELECT t.kind, o.revision_id AS old_id, {_NEW_ID} AS new_id
      FROM conv_history_targets t
      JOIN conv.passage_revision_originals o ON o.kind = t.kind AND o.redaction_id = t.redaction_id
     WHERE {_month(_millis("o.revision_id"))} <> {_month("t.at")}
    UNION ALL
    SELECT t.kind, t.redact_id, {_NEW_ID}
      FROM conv_history_targets t
     WHERE {_month(_millis("t.redact_id"))} <> {_month("t.at")}
) m
"""  # noqa: S608

_REDACTION_MOVES = f"""
CREATE TEMP TABLE conv_history_redaction_moves ON COMMIT DROP AS
SELECT t.kind, t.redaction_id AS old_id, {_NEW_ID} AS new_id
  FROM conv_history_targets t
 WHERE {_month(_millis("t.redaction_id"))} <> {_month("t.at")}
"""  # noqa: S608


def _columns(bind, table: str, key: str) -> tuple[str, str]:
    """*table*'s stored columns, and the same list with *key* read from ``m.new_id`` (for ``INSERT ... SELECT``)."""
    names = bind.execute(
        text(
            "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:t) AND attnum > 0"
            " AND NOT attisdropped AND attgenerated = '' ORDER BY attnum"
        ),
        {"t": table},
    ).scalars()
    names = list(names)
    quoted = ", ".join(f'"{n}"' for n in names)
    selected = ", ".join("m.new_id" if n == key else f'x."{n}"' for n in names)
    return quoted, selected


def _move(bind, table: str, moves: str, repoint: list[tuple[str, str]]) -> None:
    """Copy the rows of *table* listed in *moves* under their new ids, point *repoint* at the copies, drop the old."""
    columns, selected = _columns(bind, table, "id")
    bind.execute(
        text(
            f"INSERT INTO {table} ({columns}) SELECT {selected} FROM {table} x"  # noqa: S608
            f" JOIN {moves} m ON m.kind = x.kind AND m.old_id = x.id"
        )
    )
    for referencing, column in repoint:
        bind.execute(
            text(
                f"UPDATE {referencing} y SET {column} = m.new_id FROM {moves} m"  # noqa: S608
                f" WHERE y.kind = m.kind AND y.{column} = m.old_id"
            )
        )
    bind.execute(text(f"DELETE FROM {table} x USING {moves} m WHERE x.kind = m.kind AND x.id = m.old_id"))  # noqa: S608


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    bind.execute(text(_TARGETS))
    bind.execute(text(_REVISION_MOVES))
    bind.execute(text(_REDACTION_MOVES))
    _move(
        bind,
        "conv.passage_revisions",
        "conv_history_revision_moves",
        [("conv.passage_revision_originals", "revision_id"), ("conv.passage_redactions", "revision_id")],
    )
    _move(
        bind,
        "conv.passage_redactions",
        "conv_history_redaction_moves",
        [("conv.passage_revision_originals", "redaction_id")],
    )
    # The ``redact`` row names its redaction in its details.
    bind.execute(
        text(
            "UPDATE conv.passage_revisions x"
            " SET details = jsonb_set(x.details, '{redaction_id}', to_jsonb(m.new_id::text))"
            " FROM conv_history_redaction_moves m"
            " WHERE x.kind = m.kind AND x.action = 'redact' AND x.details->>'redaction_id' = m.old_id::text"
        )
    )


def downgrade() -> None:
    """Nothing to undo: the moved rows are read by key in either version."""
