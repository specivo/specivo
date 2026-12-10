"""Transcript redaction: the hidden text of passages and of their history, and the ``redact`` revision action.

Create Date: 2026-12-03
Revision ID: 0111
Revises: 0110

Touches only schema ``conv``. Adds ``redact`` to
``ck_passage_revisions_action`` and two tables
(``specivo.conversations.services.transcript_redaction``), partitioned like
the passages (``LIST (kind)``, then by month of the UUID v7 key, with the
current month and three ahead and a default partition for ``meeting``):

- ``conv.passage_redactions``: one row per redaction, with the hidden span of
  the passage's text (``start``, ``end``, ``text``; none for a redaction of a
  passage's history only) and its ``redact`` revision row;
- ``conv.passage_revision_originals``: the text columns of each revision row a
  redaction hid, as they were, keyed and partitioned by the revision's id.

No existing row changes on upgrade; nothing needs to be run after it.

Downgrade: the older release cannot hide text from anyone, so it never gets
the hidden text back. The downgrade drops both tables, and with them the text
they hold, while passages and history keep the ``[redacted]`` placeholder: a
downgrade purges redacted text for good, administrators included. It deletes
the ``redact`` rows of the history, which the older constraint does not allow.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from alembic import op

revision = "0111"
down_revision = "0110"
branch_labels = None
depends_on = None

_MONTHS_AHEAD = 3
_OLD_ACTIONS = ("edit_text", "change_speaker", "split", "merge", "delete", "import", "verify", "unverify")
_NEW_ACTIONS = (*_OLD_ACTIONS, "redact")
_SPAN_CHECK = (
    '(start IS NULL AND "end" IS NULL AND text IS NULL) OR '
    '(start IS NOT NULL AND "end" IS NOT NULL AND text IS NOT NULL AND start >= 0 AND "end" > start)'
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _add_months(month: date, count: int) -> date:
    index = month.year * 12 + month.month - 1 + count
    return date(index // 12, index % 12 + 1, 1)


def _lower_bound(month: date) -> str:
    """The smallest UUID v7 of *month*: its first instant (UTC) in milliseconds, every other bit zero."""
    ms = (datetime(month.year, month.month, 1, tzinfo=UTC) - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(
        milliseconds=1
    )
    raw = f"{ms << 80:032x}"
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"


def _partitions(table: str, kind: str, key: str = "id") -> None:
    """As in 0105: the partition of *table* for *kind* by month of *key*, this month and three ahead, a default."""
    op.execute(
        f"CREATE TABLE conv.{table}_{kind} PARTITION OF conv.{table} FOR VALUES IN ('{kind}') PARTITION BY RANGE ({key})"
    )
    first = datetime.now(UTC).date().replace(day=1)
    for offset in range(_MONTHS_AHEAD + 1):
        month = _add_months(first, offset)
        op.execute(
            f"CREATE TABLE conv.{table}_{kind}_{month.year:04d}_{month.month:02d} PARTITION OF conv.{table}_{kind}"
            f" FOR VALUES FROM ('{_lower_bound(month)}') TO ('{_lower_bound(_add_months(month, 1))}')"
        )
    op.execute(f"CREATE TABLE conv.{table}_{kind}_default PARTITION OF conv.{table}_{kind} DEFAULT")


def _actions(values: tuple[str, ...]) -> None:
    op.execute("ALTER TABLE conv.passage_revisions DROP CONSTRAINT ck_passage_revisions_action")
    op.execute(
        f"ALTER TABLE conv.passage_revisions ADD CONSTRAINT ck_passage_revisions_action CHECK ({_in('action', values)})"
    )


def upgrade() -> None:
    _actions(_NEW_ACTIONS)
    op.execute(
        f"""
        CREATE TABLE conv.passage_redactions (
            kind VARCHAR(8) NOT NULL,
            id UUID NOT NULL,
            conversation_id BIGINT NOT NULL,
            passage_number INTEGER NOT NULL,
            revision_id UUID NOT NULL,
            start INTEGER,
            "end" INTEGER,
            text TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (kind, id),
            CONSTRAINT fk_passage_redactions_revision FOREIGN KEY (kind, revision_id)
                REFERENCES conv.passage_revisions (kind, id) ON DELETE CASCADE,
            CONSTRAINT ck_passage_redactions_span CHECK ({_SPAN_CHECK})
        ) PARTITION BY LIST (kind)
        """
    )
    op.execute("CREATE INDEX ix_passage_redactions_conversation_id ON conv.passage_redactions (conversation_id)")
    op.execute("CREATE INDEX ix_passage_redactions_revision ON conv.passage_redactions (kind, revision_id)")
    _partitions("passage_redactions", "meeting")
    op.execute(
        """
        CREATE TABLE conv.passage_revision_originals (
            kind VARCHAR(8) NOT NULL,
            revision_id UUID NOT NULL,
            conversation_id BIGINT NOT NULL,
            redaction_id UUID NOT NULL,
            old_text TEXT,
            new_text TEXT,
            details JSONB,
            PRIMARY KEY (kind, revision_id),
            CONSTRAINT fk_passage_revision_originals_revision FOREIGN KEY (kind, revision_id)
                REFERENCES conv.passage_revisions (kind, id) ON DELETE CASCADE,
            CONSTRAINT fk_passage_revision_originals_redaction FOREIGN KEY (kind, redaction_id)
                REFERENCES conv.passage_redactions (kind, id) ON DELETE CASCADE
        ) PARTITION BY LIST (kind)
        """
    )
    op.execute(
        "CREATE INDEX ix_passage_revision_originals_redaction ON conv.passage_revision_originals (kind, redaction_id)"
    )
    _partitions("passage_revision_originals", "meeting", key="revision_id")


def downgrade() -> None:
    op.execute("DROP TABLE conv.passage_revision_originals")
    op.execute("DROP TABLE conv.passage_redactions")
    op.execute("DELETE FROM conv.passage_revisions WHERE action = 'redact'")
    _actions(_OLD_ACTIONS)
