"""Relation history names each still existing relation from its own side.

Create Date: 2026-12-02
Revision ID: 0107
Revises: 0106

From 0.14.0 until this release, a relation created with a reversed type
(``follows``, ``blocked``, ``duplicated``, ``copied_from``) was stored the
canonical way round (``precedes``, ``blocks``, ``duplicates``, ``copied_to``,
issues swapped) but its two history entries kept the type as given: the
stored ``issue_from`` got the reversed type, the stored ``issue_to`` the
canonical one. "A follows B" read "follows A" on B and "precedes B" on A.

This revision swaps ``journal_details.prop_key`` back for the relations that
still exist. An entry belongs to a relation when all of these hold:

- it is the "added" entry of a relation detail (``property = 'relation'``,
  ``old_value`` null) in a journal of one of the relation's issues;
- the journal was written in the transaction that inserted the relation
  (``journals.created_at = issue_relations.created_at``: both default to
  ``now()``, the transaction's start time, and the relation service writes the
  history in that transaction);
- ``new_value`` is a key of the other issue: its current key, a key it had
  before a move (``issue_ref_aliases``) or under a renamed project key
  (``project_key_aliases``).

A relation is fixed only when its ``issue_from`` entry shows the reversed
type, which the fixed code never writes there, and its ``issue_to`` entry
shows the canonical type: both are swapped together. It is skipped when either
side has no such entry or more than one (a twin in the opposite direction made
in the same transaction and deleted since, for example), and when its twin
(same type, issues swapped) was inserted in the same transaction and still
exists: the entries could belong to either. Entries written since the fix show
the canonical type on the ``issue_from`` side and never match. Entries of a
deleted or re-created relation have no relation with their timestamp and stay
as they are: a buggy pair then looks exactly like a correct pair of the
opposite type. "Removed" entries were always written with the stored type.

Every changed row is recorded in ``relation_history_fix_0107`` (detail id, the
key before and after), kept until the downgrade, which restores exactly those
rows (still showing the value this revision wrote) and drops the table. The
table is not a model: ``alembic/env.py`` keeps autogenerate from dropping it.
"""

from __future__ import annotations

from alembic import op

revision = "0107"
down_revision = "0106"
branch_labels = None
depends_on = None

_FIX_TABLE = "relation_history_fix_0107"

# The keys issue {issue} was known by: current, before a move, under an old project key.
_ISSUE_KEYS = """
    SELECT i.project_key || '-' || i.sequence_number FROM issues i WHERE i.id = {issue}
    UNION ALL
    SELECT a.old_project_key || '-' || a.old_sequence_number FROM issue_ref_aliases a WHERE a.issue_id = {issue}
    UNION ALL
    SELECT pka.old_key || '-' || i.sequence_number
    FROM issues i JOIN project_key_aliases pka ON pka.project_id = i.project_id
    WHERE i.id = {issue}
"""

# The "added" entries written with relation r, on issue {side} about issue {other}, labelled {label}.
_ADDED_ENTRY = """
    SELECT d.id AS detail_id
    FROM journals j
    JOIN journal_details d ON d.journal_id = j.id
    WHERE j.issue_id = {side}
      AND j.created_at = r.created_at
      AND d.property = 'relation'
      AND d.old_value IS NULL
      AND d.prop_key = {label}
      AND d.new_value IN ({keys})
"""

_UPGRADE = f"""
WITH pairs(canonical, reversed) AS (
    VALUES ('precedes', 'follows'), ('blocks', 'blocked'),
           ('duplicates', 'duplicated'), ('copied_to', 'copied_from')
),
candidates AS (
    SELECT r.id, r.issue_from_id, r.issue_to_id, r.created_at, p.canonical, p.reversed
    FROM issue_relations r
    JOIN pairs p ON p.canonical = r.relation_type
    WHERE NOT EXISTS (
        SELECT 1 FROM issue_relations twin
        WHERE twin.issue_from_id = r.issue_to_id
          AND twin.issue_to_id = r.issue_from_id
          AND twin.relation_type = r.relation_type
          AND twin.created_at = r.created_at
    )
),
from_side AS (
    SELECT r.id AS relation_id, e.detail_id, r.reversed AS old_prop_key, r.canonical AS new_prop_key,
           count(*) OVER (PARTITION BY r.id) AS matches
    FROM candidates r
    CROSS JOIN LATERAL ({
    _ADDED_ENTRY.format(side="r.issue_from_id", label="r.reversed", keys=_ISSUE_KEYS.format(issue="r.issue_to_id"))
}) e
),
to_side AS (
    SELECT r.id AS relation_id, e.detail_id, r.canonical AS old_prop_key, r.reversed AS new_prop_key,
           count(*) OVER (PARTITION BY r.id) AS matches
    FROM candidates r
    CROSS JOIN LATERAL ({
    _ADDED_ENTRY.format(side="r.issue_to_id", label="r.canonical", keys=_ISSUE_KEYS.format(issue="r.issue_from_id"))
}) e
),
fixed AS (
    SELECT relation_id FROM from_side WHERE matches = 1
    INTERSECT
    SELECT relation_id FROM to_side WHERE matches = 1
)
INSERT INTO {_FIX_TABLE} (journal_detail_id, old_prop_key, new_prop_key)
SELECT detail_id, old_prop_key, new_prop_key FROM from_side WHERE relation_id IN (SELECT relation_id FROM fixed)
UNION ALL
SELECT detail_id, old_prop_key, new_prop_key FROM to_side WHERE relation_id IN (SELECT relation_id FROM fixed)
ON CONFLICT (journal_detail_id) DO NOTHING
"""  # noqa: S608 - fixed SQL fragments, no input


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE {_FIX_TABLE} (
            journal_detail_id integer PRIMARY KEY REFERENCES journal_details (id) ON DELETE CASCADE,
            old_prop_key varchar(255) NOT NULL,
            new_prop_key varchar(255) NOT NULL
        )
        """
    )
    op.execute(
        f"COMMENT ON TABLE {_FIX_TABLE} IS "
        "'Relation history entries swapped by migration 0107; its downgrade restores and drops them.'"
    )
    op.execute(_UPGRADE)
    op.execute(
        """
        UPDATE journal_details d SET prop_key = f.new_prop_key
        FROM relation_history_fix_0107 f
        WHERE d.id = f.journal_detail_id
        """
    )


def downgrade() -> None:
    # Only rows still showing what the upgrade wrote; a detail deleted since is simply gone.
    # Without the record (dropped by hand) nothing can be restored exactly, so nothing is.
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('relation_history_fix_0107') IS NOT NULL THEN
                UPDATE journal_details d SET prop_key = f.old_prop_key
                FROM relation_history_fix_0107 f
                WHERE d.id = f.journal_detail_id AND d.prop_key = f.new_prop_key;
            END IF;
        END $$
        """
    )
    op.execute(f"DROP TABLE IF EXISTS {_FIX_TABLE}")
