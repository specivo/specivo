"""Excerpts: one citable selection of passages behind passage links, decision sources and action items.

Create Date: 2026-12-09
Revision ID: 0133
Revises: 0132

Adds, in schema ``conv``:

- ``conv.excerpts`` (the conversation, ``ON DELETE CASCADE``; an optional
  title; the provenance columns as plain ids, since ``conv`` has no foreign
  key into core; timestamps);
- ``conv.excerpt_parts`` (the excerpt, ``ON DELETE CASCADE``; its
  conversation; ``position`` from 1 in time order; the first and last
  passage by id and number, the offsets and ``span_dropped_at``, under the
  checks passage links had).

Converts, in core:

- ``passage_links``: every link gets a one-part excerpt of its passage,
  range and offsets as they are (with the link's provenance and time), and
  points at it by ``excerpt_id`` (no foreign key, the boundary allows none);
  the passage columns, their checks and indexes go; one link per excerpt,
  type and target (``uq_passage_links_issue`` / ``_wiki_page``).
- ``decisions.source_passage_id`` becomes ``source_excerpt_id``: a
  one-part excerpt of that whole passage, in the decision's meeting.
- ``meeting_action_items.source_passage_id`` becomes ``excerpt_id``
  likewise.

A decision or action item whose passage is no longer in its meeting's
transcript (or whose meeting is gone) loses the passage, as it would have
shown nothing of it. A link whose conversation is gone (an orphan the sweep
reports, never shown) is deleted.

The downgrade puts each link, decision and action item back on the first
part of its excerpt: an excerpt of several parts is reduced to its first
(the later parts are lost). Links that then repeat one passage, type and
target keep the oldest. Excerpts nothing points at are dropped with the
tables.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision = "0133"
down_revision = "0132"
branch_labels = None
depends_on = None

_CONV = "conv"
_LINKS = "passage_links"
_ITEMS = "meeting_action_items"
_ORIGINS = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
_STAMP = (
    "origin",
    "origin_detail",
    "created_by_id",
    "created_via_api_key_id",
    "created_agent_session_id",
    "created_on_behalf_of_id",
    "created_autonomous",
)
_SPAN_CHECK = (
    "(end_passage_id IS NULL AND ((span_start IS NULL AND span_end IS NULL) OR "
    "(span_start IS NOT NULL AND span_end IS NOT NULL AND span_start >= 0 AND span_end > span_start))) OR "
    "(end_passage_id IS NOT NULL AND (span_start IS NULL OR span_start > 0) AND (span_end IS NULL OR span_end > 0))"
)
_RANGE_CHECK = (
    "(end_passage_id IS NULL AND end_passage_number IS NULL) OR "
    "(end_passage_id IS NOT NULL AND end_passage_number IS NOT NULL AND end_passage_id <> passage_id)"
)
_ITEM_SOURCES = "source_issue_id, source_journal_id, source_wiki_page_id"
_DECISION_CHECK_OLD = (
    f"num_nonnulls({_ITEM_SOURCES}, source_meeting_id) <= 1 AND "
    f"(source_passage_id IS NULL OR num_nonnulls({_ITEM_SOURCES}) = 0)"
)
_DECISION_CHECK_NEW = (
    f"num_nonnulls({_ITEM_SOURCES}, source_meeting_id) <= 1 AND "
    f"(source_excerpt_id IS NULL OR num_nonnulls({_ITEM_SOURCES}) = 0)"
)
_TARGETS = (("issue", "target_issue_id"), ("wiki_page", "target_wiki_page_id"))
_STAMP_LIST = ", ".join(_STAMP)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _partial_index(table: str, column: str, schema: str | None = None) -> None:
    op.create_index(
        f"ix_{table}_{column}", table, [column], schema=schema, postgresql_where=sa.text(f"{column} IS NOT NULL")
    )


# ---------------------------------------------------------------------------
# Upgrade
# ---------------------------------------------------------------------------


def _create_tables() -> None:
    op.create_table(
        "excerpts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.BigInteger(),
            sa.ForeignKey(f"{_CONV}.conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("origin", sa.String(12), nullable=False, server_default=sa.text("'unknown'")),
        sa.Column("origin_detail", sa.String(64), nullable=True),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("created_via_api_key_id", sa.BigInteger(), nullable=True),
        sa.Column("created_agent_session_id", sa.Integer(), nullable=True),
        sa.Column("created_on_behalf_of_id", sa.Integer(), nullable=True),
        sa.Column("created_autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        # Which row an excerpt was made for while converting (dropped at the end of the upgrade).
        sa.Column("made_for", sa.String(12), nullable=True),
        sa.Column("made_for_id", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(_in("origin", _ORIGINS), name="ck_excerpts_origin"),
        sa.CheckConstraint("title IS NULL OR length(btrim(title)) > 0", name="ck_excerpts_title"),
        schema=_CONV,
    )
    op.create_index("ix_excerpts_conversation_id", "excerpts", ["conversation_id", "id"], schema=_CONV)
    op.create_table(
        "excerpt_parts",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "excerpt_id", sa.BigInteger(), sa.ForeignKey(f"{_CONV}.excerpts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("conversation_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("passage_id", UUID(as_uuid=True), nullable=False),
        sa.Column("passage_number", sa.Integer(), nullable=False),
        sa.Column("end_passage_id", UUID(as_uuid=True), nullable=True),
        sa.Column("end_passage_number", sa.Integer(), nullable=True),
        sa.Column("span_start", sa.Integer(), nullable=True),
        sa.Column("span_end", sa.Integer(), nullable=True),
        sa.Column("span_dropped_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("excerpt_id", "position", name="uq_excerpt_parts_excerpt_position"),
        sa.CheckConstraint("position > 0", name="ck_excerpt_parts_position"),
        sa.CheckConstraint(_SPAN_CHECK, name="ck_excerpt_parts_span"),
        sa.CheckConstraint(_RANGE_CHECK, name="ck_excerpt_parts_range"),
        schema=_CONV,
    )
    op.create_index("ix_excerpt_parts_passage_id", "excerpt_parts", ["passage_id"], schema=_CONV)
    op.create_index(
        "ix_excerpt_parts_end_passage_id",
        "excerpt_parts",
        ["end_passage_id"],
        schema=_CONV,
        postgresql_where=sa.text("end_passage_id IS NOT NULL"),
    )
    op.create_index("ix_excerpt_parts_conversation_id", "excerpt_parts", ["conversation_id"], schema=_CONV)


def _links_up() -> None:
    """One excerpt per link, of the link's passage, range and offsets, with the link's provenance and time."""
    # A link of a conversation that is gone could never show (the orphan sweep reports such rows); it goes.
    op.execute(
        "DELETE FROM passage_links l"
        " WHERE NOT EXISTS (SELECT 1 FROM conv.conversations c WHERE c.id = l.conversation_id)"
    )
    op.execute(
        f"""
        INSERT INTO conv.excerpts (conversation_id, {_STAMP_LIST}, created_at, updated_at, made_for, made_for_id)
        SELECT conversation_id, {_STAMP_LIST}, created_at, created_at, 'link', id FROM passage_links
        ORDER BY id
        """  # noqa: S608 - fixed SQL fragments, no input
    )
    op.execute(
        """
        INSERT INTO conv.excerpt_parts (excerpt_id, conversation_id, position, passage_id, passage_number,
                                        end_passage_id, end_passage_number, span_start, span_end, span_dropped_at)
        SELECT e.id, l.conversation_id, 1, l.passage_id, l.passage_number,
               l.end_passage_id, l.end_passage_number, l.span_start, l.span_end, l.span_dropped_at
        FROM passage_links l JOIN conv.excerpts e ON e.made_for = 'link' AND e.made_for_id = l.id
        """
    )
    op.add_column(_LINKS, sa.Column("excerpt_id", sa.BigInteger(), nullable=True))
    op.execute(
        """
        UPDATE passage_links l SET excerpt_id = e.id
        FROM conv.excerpts e WHERE e.made_for = 'link' AND e.made_for_id = l.id
        """
    )
    op.alter_column(_LINKS, "excerpt_id", nullable=False)
    for name, _column in _TARGETS:
        op.drop_index(f"uq_passage_links_{name}", table_name=_LINKS)
    op.drop_index("ix_passage_links_passage_id", table_name=_LINKS)
    op.drop_index("ix_passage_links_end_passage_id", table_name=_LINKS)
    op.drop_constraint("ck_passage_links_span", _LINKS, type_="check")
    op.drop_constraint("ck_passage_links_range", _LINKS, type_="check")
    for column in (
        "passage_id",
        "passage_number",
        "end_passage_id",
        "end_passage_number",
        "span_start",
        "span_end",
        "span_dropped_at",
    ):
        op.drop_column(_LINKS, column)
    op.create_index("ix_passage_links_excerpt_id", _LINKS, ["excerpt_id"])
    for name, column in _TARGETS:
        op.create_index(
            f"uq_passage_links_{name}",
            _LINKS,
            ["excerpt_id", "link_type", column],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )


def _whole_passage_excerpts(kind: str, table: str, meeting_column: str) -> None:
    """A one-part excerpt of the whole passage of each row of *table* whose passage is in its meeting."""
    op.execute(
        f"""
        INSERT INTO conv.excerpts (conversation_id, {_STAMP_LIST}, created_at, updated_at, made_for, made_for_id)
        SELECT m.conversation_id, {", ".join(f"t.{c}" for c in _STAMP)}, t.created_at, t.created_at, '{kind}', t.id
        FROM {table} t
        JOIN meetings m ON m.id = t.{meeting_column}
        JOIN conv.passages p ON p.id = t.source_passage_id AND p.conversation_id = m.conversation_id
        WHERE t.source_passage_id IS NOT NULL
        ORDER BY t.id
        """  # noqa: S608 - fixed SQL fragments, no input
    )
    op.execute(
        f"""
        INSERT INTO conv.excerpt_parts (excerpt_id, conversation_id, position, passage_id, passage_number)
        SELECT e.id, e.conversation_id, 1, p.id, p.number
        FROM conv.excerpts e
        JOIN {table} t ON e.made_for = '{kind}' AND e.made_for_id = t.id
        JOIN conv.passages p ON p.id = t.source_passage_id AND p.conversation_id = e.conversation_id
        """  # noqa: S608 - fixed SQL fragments, no input
    )


def _decisions_up() -> None:
    _whole_passage_excerpts("decision", "decisions", "source_meeting_id")
    op.add_column("decisions", sa.Column("source_excerpt_id", sa.BigInteger(), nullable=True))
    op.execute(
        """
        UPDATE decisions d SET source_excerpt_id = e.id
        FROM conv.excerpts e WHERE e.made_for = 'decision' AND e.made_for_id = d.id
        """
    )
    op.drop_constraint("ck_decisions_one_source", "decisions", type_="check")
    op.drop_index("ix_decisions_source_passage_id", table_name="decisions")
    op.drop_column("decisions", "source_passage_id")
    op.create_check_constraint("ck_decisions_one_source", "decisions", _DECISION_CHECK_NEW)
    _partial_index("decisions", "source_excerpt_id")


def _items_up() -> None:
    _whole_passage_excerpts("item", _ITEMS, "meeting_id")
    op.add_column(_ITEMS, sa.Column("excerpt_id", sa.BigInteger(), nullable=True))
    op.execute(
        """
        UPDATE meeting_action_items i SET excerpt_id = e.id
        FROM conv.excerpts e WHERE e.made_for = 'item' AND e.made_for_id = i.id
        """
    )
    op.drop_index(f"ix_{_ITEMS}_source_passage_id", table_name=_ITEMS)
    op.drop_column(_ITEMS, "source_passage_id")
    _partial_index(_ITEMS, "excerpt_id")


def upgrade() -> None:
    _create_tables()
    _links_up()
    _decisions_up()
    _items_up()
    op.drop_column("excerpts", "made_for", schema=_CONV)
    op.drop_column("excerpts", "made_for_id", schema=_CONV)


# ---------------------------------------------------------------------------
# Downgrade
# ---------------------------------------------------------------------------

#: The first part of each excerpt (the downgrade keeps only that one).
_FIRST_PART = "(SELECT DISTINCT ON (excerpt_id) * FROM conv.excerpt_parts ORDER BY excerpt_id, position)"


def _links_down() -> None:
    for column in ("passage_id", "end_passage_id"):
        op.add_column(_LINKS, sa.Column(column, UUID(as_uuid=True), nullable=True))
    for column in ("passage_number", "end_passage_number", "span_start", "span_end"):
        op.add_column(_LINKS, sa.Column(column, sa.Integer(), nullable=True))
    op.add_column(_LINKS, sa.Column("span_dropped_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        f"""
        UPDATE passage_links l SET passage_id = f.passage_id, passage_number = f.passage_number,
               end_passage_id = f.end_passage_id, end_passage_number = f.end_passage_number,
               span_start = f.span_start, span_end = f.span_end, span_dropped_at = f.span_dropped_at
        FROM {_FIRST_PART} f WHERE f.excerpt_id = l.excerpt_id
        """  # noqa: S608 - fixed SQL fragments, no input
    )
    op.execute("DELETE FROM passage_links WHERE passage_id IS NULL")
    # Several excerpts may start the same way: keep one link per passage, type and target, a held one
    # before a rejected suggestion, then the oldest.
    op.execute(
        """
        DELETE FROM passage_links WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (
                    PARTITION BY passage_id, link_type, target_issue_id, target_wiki_page_id
                    ORDER BY (rejected_at IS NOT NULL), id
                ) AS rank
                FROM passage_links
            ) ranked WHERE rank > 1
        )
        """
    )
    op.alter_column(_LINKS, "passage_id", nullable=False)
    op.alter_column(_LINKS, "passage_number", nullable=False)
    for name, _column in _TARGETS:
        op.drop_index(f"uq_passage_links_{name}", table_name=_LINKS)
    op.drop_index("ix_passage_links_excerpt_id", table_name=_LINKS)
    op.drop_column(_LINKS, "excerpt_id")
    op.create_check_constraint("ck_passage_links_span", _LINKS, _SPAN_CHECK)
    op.create_check_constraint("ck_passage_links_range", _LINKS, _RANGE_CHECK)
    op.create_index("ix_passage_links_passage_id", _LINKS, ["passage_id"])
    op.create_index(
        "ix_passage_links_end_passage_id",
        _LINKS,
        ["end_passage_id"],
        postgresql_where=sa.text("end_passage_id IS NOT NULL"),
    )
    for name, column in _TARGETS:
        op.create_index(
            f"uq_passage_links_{name}",
            _LINKS,
            ["passage_id", "link_type", column],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )


def _decisions_down() -> None:
    op.add_column("decisions", sa.Column("source_passage_id", UUID(as_uuid=True), nullable=True))
    op.execute(
        f"""
        UPDATE decisions d SET source_passage_id = f.passage_id
        FROM {_FIRST_PART} f WHERE f.excerpt_id = d.source_excerpt_id
        """  # noqa: S608 - fixed SQL fragments, no input
    )
    op.drop_constraint("ck_decisions_one_source", "decisions", type_="check")
    op.drop_index("ix_decisions_source_excerpt_id", table_name="decisions")
    op.drop_column("decisions", "source_excerpt_id")
    op.create_check_constraint("ck_decisions_one_source", "decisions", _DECISION_CHECK_OLD)
    _partial_index("decisions", "source_passage_id")


def _items_down() -> None:
    op.add_column(_ITEMS, sa.Column("source_passage_id", UUID(as_uuid=True), nullable=True))
    op.execute(
        f"""
        UPDATE meeting_action_items i SET source_passage_id = f.passage_id
        FROM {_FIRST_PART} f WHERE f.excerpt_id = i.excerpt_id
        """  # noqa: S608 - fixed SQL fragments, no input
    )
    op.drop_index(f"ix_{_ITEMS}_excerpt_id", table_name=_ITEMS)
    op.drop_column(_ITEMS, "excerpt_id")
    _partial_index(_ITEMS, "source_passage_id")


def downgrade() -> None:
    _links_down()
    _decisions_down()
    _items_down()
    op.drop_table("excerpt_parts", schema=_CONV)
    op.drop_table("excerpts", schema=_CONV)
