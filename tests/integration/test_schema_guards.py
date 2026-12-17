"""The database keeps the index rules: no redundant index, no foreign key without an index.

The checks (``tests/integration/schema_guards.py``) read the catalogue of the
migrated test database. The scratch-model tests create tables from a throwaway
``MetaData`` inside the test's transaction (rolled back afterwards) and prove
that each check fails on a violation and passes the look-alikes that are not
one: indexes are compared by definition, never by name.

A failure on the real schema means a new index another one already covers
(drop it, or add it with a comment saying which query needs its smaller size
and list it in ``_REDUNDANT_ALLOWED``), or a new foreign key with no index
(add one, partial ``WHERE col IS NOT NULL`` when the column is mostly null, or
list it in ``_BARE_FK_ALLOWED`` with the reason it needs none).

A foreign key needs an index when its parent row is deleted (or its key
changed) in normal use: without one, each deleted parent reads the whole
child table. It needs none when its table is small, or when the parent is
never deleted and no read starts from the column, as on the large,
write-heavy tables of migration 0154.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Column, ForeignKey, Index, Integer, MetaData, String, Table, UniqueConstraint, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from tests.integration.schema_guards import bare_foreign_keys, load_foreign_keys, load_indexes, redundant_indexes

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Indexes a query needs despite a longer index led by the same columns: "schema.table: name" -> why.
_REDUNDANT_ALLOWED: dict[str, str] = {}

_PATTERN = "a few recurring patterns per project; the parent is never deleted"
#: Users are deactivated, never deleted (several of their foreign keys are RESTRICT).
_USER = "users are never deleted; no read starts from this column"
_LOOKUP = "a lookup row (tracker, status, priority) that is never deleted; too unselective to help a read"
#: Foreign keys that need no index of their own: "schema.table.(columns)" -> why.
_BARE_FK_ALLOWED: dict[str, str] = {
    "public.trackers.(default_status_id)": "a lookup table of a few rows",
    "public.issue_categories.(assigned_to_id)": "a few categories per project; " + _USER,
    "public.project_embedding_configs.(model_id)": "one row per project and model",
    # The partition key of a list partition per model: retiring a model drops its partition.
    "public.chunk_embeddings.(model_id)": "the partition key; one partition per model",
    "public.entity_vectors.(model_id)": "the partition key; one partition per model",
    "public.recurring_patterns.(author_id)": _PATTERN,
    "public.recurring_patterns.(template_assigned_to_id)": _PATTERN,
    "public.recurring_patterns.(template_priority_id)": _PATTERN,
    "public.recurring_patterns.(template_status_id)": _PATTERN,
    "public.recurring_patterns.(template_tracker_id)": _PATTERN,
    # The write-heavy tables (migration 0154): every index is paid for on each write.
    "public.ai_usage_entries.(marginal_currency)": "currencies are never deleted; reads filter by currency last",
    "public.ai_usage_entries.(api_equivalent_currency)": "currencies are never deleted; reads filter by currency last",
    "public.ai_usage_entries.(reported_cost_currency)": "currencies are never deleted; no read by it",
    "public.ai_usage_entries.(excluded_by_id)": _USER,
    "public.ai_usage_entries.(tool_slug)": "AI tools are never deleted; the tool filter comes with a person or project",
    "public.ai_usage_entries.(billing_account_id)": "billing accounts are never deleted; re-billing reads in id order",
    "public.agent_work_activities.(reporter_user_id)": _USER,
    "public.agent_work_activities.(tool_slug)": "AI tools are never deleted; no read by it",
    "public.entity_links.(created_by_id)": _USER,
    "public.entity_links.(created_on_behalf_of_id)": _USER,
    "public.entity_links.(confirmed_by_id)": _USER,
    "public.entity_links.(confirmed_on_behalf_of_id)": _USER,
    "public.journals.(edited_by_id)": _USER,
    "public.journals.(resolved_by_id)": _USER,
    "public.journals.(on_behalf_of_id)": _USER,
    "public.issues.(on_behalf_of_id)": _USER + " (read only together with the author)",
    "public.issues.(tracker_id)": _LOOKUP,
    "public.issues.(priority_id)": _LOOKUP,
}


async def _connection(db_session: AsyncSession) -> AsyncConnection:
    return await db_session.connection()


async def test_no_index_is_redundant(db_session: AsyncSession) -> None:
    conn = await _connection(db_session)
    found = [
        entry for entry in redundant_indexes(await load_indexes(conn)) if entry.split(" (")[0] not in _REDUNDANT_ALLOWED
    ]
    assert found == []


async def test_every_foreign_key_leads_an_index(db_session: AsyncSession) -> None:
    conn = await _connection(db_session)
    assert bare_foreign_keys(await load_indexes(conn), await load_foreign_keys(conn), _BARE_FK_ALLOWED) == []


async def test_every_allowed_bare_foreign_key_is_one_and_says_why(db_session: AsyncSession) -> None:
    """An entry goes when its key gets an index (or goes away), and none is left without a reason."""
    conn = await _connection(db_session)
    bare = {
        entry.split(" [")[0] for entry in bare_foreign_keys(await load_indexes(conn), await load_foreign_keys(conn))
    }
    assert sorted(set(_BARE_FK_ALLOWED) - bare) == []
    assert [key for key, reason in _BARE_FK_ALLOWED.items() if not reason.strip()] == []


def _scratch_tables() -> MetaData:
    metadata = MetaData()
    Table("guard_scratch_parent", metadata, Column("id", Integer, primary_key=True))
    Table(
        "guard_scratch_child",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("parent_id", ForeignKey("guard_scratch_parent.id"), nullable=False),
        Column("note", String(20)),
        Column("kind", String(20)),
        # The same definition under two names: a duplicate.
        Index("guard_scratch_child_parent_note", "parent_id", "note"),
        Index("guard_scratch_child_twin", "parent_id", "note"),
        # Its column leads the two above: redundant.
        Index("guard_scratch_child_parent", "parent_id"),
        # Same columns, other predicate: not redundant.
        Index("guard_scratch_child_parent_kind", "parent_id", postgresql_where=text("kind IS NOT NULL")),
        # Same columns, other order: not redundant.
        Index("guard_scratch_child_note_parent", "note", "parent_id"),
        # A unique index whose column leads another: it enforces something, so it stays.
        UniqueConstraint("kind", name="guard_scratch_child_kind_key"),
        Index("guard_scratch_child_kind_note", "kind", "note"),
        # The same columns with NULLS NOT DISTINCT enforce another rule: not a duplicate.
        Index("guard_scratch_child_kind_nnd", "kind", unique=True, postgresql_nulls_not_distinct=True),
        # A unique index on (label, lower(note)) leads with label: the plain one is redundant.
        Column("label", String(20)),
        Index("guard_scratch_child_label", "label"),
        Index("guard_scratch_child_label_lower_note", "label", text("lower(note)"), unique=True),
        # An expression first leads with no column: the plain index on its column stays.
        Column("code", String(20)),
        Index("guard_scratch_child_code", "code"),
        Index("guard_scratch_child_lower_code", text("lower(code)"), "code"),
    )
    Table(
        "guard_scratch_bare",
        metadata,
        Column("id", Integer, primary_key=True),
        # No index at all.
        Column("parent_id", ForeignKey("guard_scratch_parent.id")),
        # Second column of an index: does not lead it.
        Column("second_id", ForeignKey("guard_scratch_parent.id")),
        Column("first_id", Integer),
        Index("guard_scratch_bare_first_second", "first_id", "second_id"),
        # A partial NOT NULL index serves the lookup.
        Column("partial_id", ForeignKey("guard_scratch_parent.id")),
        Index("guard_scratch_bare_partial", "partial_id", postgresql_where=text("partial_id IS NOT NULL")),
        # A partial index on another predicate does not.
        Column("other_id", ForeignKey("guard_scratch_parent.id")),
        Column("flag", Integer),
        Index("guard_scratch_bare_other", "other_id", postgresql_where=text("flag = 1")),
        # An INCLUDE column is not a key column: it leads nothing.
        Column("included_id", ForeignKey("guard_scratch_parent.id")),
        Index("guard_scratch_bare_flag_incl", "flag", postgresql_include=["included_id"]),
    )
    return metadata


async def _with_scratch_tables(db_session: AsyncSession) -> AsyncConnection:
    conn = await _connection(db_session)
    await conn.run_sync(_scratch_tables().create_all)
    return conn


async def test_the_redundancy_check_finds_a_duplicate_and_a_led_index_in_a_scratch_model(
    db_session: AsyncSession,
) -> None:
    conn = await _with_scratch_tables(db_session)
    found = [entry for entry in redundant_indexes(await load_indexes(conn)) if "guard_scratch" in entry]
    assert found == [
        "public.guard_scratch_child: guard_scratch_child_label (its columns lead guard_scratch_child_label_lower_note)",
        "public.guard_scratch_child: guard_scratch_child_parent (its columns lead guard_scratch_child_parent_note)",
        "public.guard_scratch_child: guard_scratch_child_twin (same definition as guard_scratch_child_parent_note)",
    ]


async def test_the_foreign_key_check_finds_the_bare_keys_of_a_scratch_model(db_session: AsyncSession) -> None:
    conn = await _with_scratch_tables(db_session)
    indexes, keys = await load_indexes(conn), await load_foreign_keys(conn)
    found = [entry for entry in bare_foreign_keys(indexes, keys, _BARE_FK_ALLOWED) if "guard_scratch" in entry]
    assert [entry.split(" [")[0] for entry in found] == [
        "public.guard_scratch_bare.(included_id)",
        "public.guard_scratch_bare.(other_id)",
        "public.guard_scratch_bare.(parent_id)",
        "public.guard_scratch_bare.(second_id)",
    ]
    # An allow-listed key is skipped, and only that one.
    allowed = {**_BARE_FK_ALLOWED, "public.guard_scratch_bare.(parent_id)": "scratch"}
    found = [entry for entry in bare_foreign_keys(indexes, keys, allowed) if "guard_scratch" in entry]
    assert [entry.split(" [")[0] for entry in found] == [
        "public.guard_scratch_bare.(included_id)",
        "public.guard_scratch_bare.(other_id)",
        "public.guard_scratch_bare.(second_id)",
    ]
