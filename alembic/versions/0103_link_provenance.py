"""Link provenance: origin, creator, the person acted for and confirmation on stored links.

Create Date: 2026-12-01
Revision ID: 0103
Revises: 0102

Adds the columns of ``ProvenanceMixin`` (``specivo/models/provenance.py``) to
``entity_links``, ``issue_relations`` and ``concept_mentions`` (plus
``rejected_at`` on mentions), ``decided_via_api_key_id`` and
``decided_on_behalf_of_id`` to ``entity_suggestions``, and ``on_behalf_of_id``
to ``journals``. ``origin`` is added nullable, backfilled, then set NOT NULL.

Backfill (never guesses a person; ``unknown`` when the data does not prove it):

- ``entity_links``, text kinds: ``text``.
- ``entity_links``, typed links: ``similarity`` with the embedding model as
  detail and ``confirmed_by_id`` / ``confirmed_at`` from the accepted
  suggestion of the same pair, when there is one, with
  ``confirmed_channel_unknown`` (the decision may have come through MCP, so it
  never reads as a person's confirmation); else ``unknown``.
- ``issue_relations``:
  1. the pair has an accepted suggestion: ``similarity``, confirmed as above;
  2. the newest history entry that added it (``journal_details.property =
     'relation'``, the other issue's key, current or old, in ``new_value``)
     carries an API key: ``agent`` with that user and key, and the user as
     "on behalf of" when it is a person (a service account's past
     ``works_for_id`` is unknown, so nothing is recorded for it). Any label
     of the type counts, from either issue: the history wrote the label as
     the caller typed it, even after from and to were swapped. Two relations
     of one type in opposite directions between the same pair may therefore
     take each other's entry; both are then attributed to that entry's user;
  3. a history entry without a key: ``unknown`` with that entry's user as the
     creator. Relation history never recorded the key before this revision,
     so it cannot tell a person's click from an agent's call;
  4. no history and an imported issue at either end: ``import`` (the source
     system as detail);
  5. otherwise ``unknown``.
- ``concept_mentions``: ``llm``, unconfirmed, nobody acted for (unknown).

Old rows get ``created_autonomous = false`` and no "on behalf of", so they read
as "unknown", never as autonomous. Each step updates only rows whose
``origin`` is still NULL, in id batches, so it is idempotent and never holds a
whole table's update in one statement. The downgrade drops every added column,
check and index; the rows themselves stay.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from alembic import op

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None

_LINK_TABLES = ("entity_links", "issue_relations", "concept_mentions")
_ORIGINS = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
_FK_COLUMNS: tuple[tuple[str, str], ...] = (
    ("created_by_id", "users"),
    ("created_via_api_key_id", "api_keys"),
    ("created_agent_session_id", "agent_sessions"),
    ("created_on_behalf_of_id", "users"),
    ("confirmed_by_id", "users"),
    ("confirmed_via_api_key_id", "api_keys"),
    ("confirmed_on_behalf_of_id", "users"),
)
_KEY_TYPE = {"users": sa.Integer(), "api_keys": sa.BigInteger(), "agent_sessions": sa.Integer()}
_BATCH = 5000

# The labels a relation's history entry may carry, per stored (canonical) type.
_RELATION_LABELS = (
    "CASE r.relation_type"
    " WHEN 'relates' THEN ARRAY['relates']"
    " WHEN 'duplicates' THEN ARRAY['duplicates', 'duplicated']"
    " WHEN 'blocks' THEN ARRAY['blocks', 'blocked']"
    " WHEN 'precedes' THEN ARRAY['precedes', 'follows']"
    " WHEN 'copied_to' THEN ARRAY['copied_to', 'copied_from']"
    " END"
)

# The accepted suggestion of the pair (source, target) of a row, in either order.
_ACCEPTED_SUGGESTION = """
    SELECT s.decided_by_id, s.decided_at, m.model_name
    FROM entity_suggestions s JOIN embedding_models m ON m.id = s.model_id
    WHERE s.status = 'accepted' AND (
        (s.source_issue_id IS NOT DISTINCT FROM {a_issue} AND s.source_wiki_page_id IS NOT DISTINCT FROM {a_page}
         AND s.target_issue_id IS NOT DISTINCT FROM {b_issue} AND s.target_wiki_page_id IS NOT DISTINCT FROM {b_page})
        OR
        (s.source_issue_id IS NOT DISTINCT FROM {b_issue} AND s.source_wiki_page_id IS NOT DISTINCT FROM {b_page}
         AND s.target_issue_id IS NOT DISTINCT FROM {a_issue} AND s.target_wiki_page_id IS NOT DISTINCT FROM {a_page})
    )
    ORDER BY s.decided_at DESC NULLS LAST, s.id DESC
    LIMIT 1
"""

# The keys an issue was known by: its current key and the keys it had before a move.
_ISSUE_KEYS = """
    SELECT i.project_key || '-' || i.sequence_number FROM issues i WHERE i.id = {issue}
    UNION ALL
    SELECT a.old_project_key || '-' || a.old_sequence_number FROM issue_ref_aliases a WHERE a.issue_id = {issue}
"""

# The newest history entry that added relation ``r``, seen from either issue.
_RELATION_JOURNAL = f"""
    SELECT j.user_id, j.api_key_id, u.is_service_account
    FROM journals j
    JOIN journal_details d ON d.journal_id = j.id
    JOIN users u ON u.id = j.user_id
    WHERE d.property = 'relation' AND d.new_value IS NOT NULL
      AND d.prop_key = ANY({_RELATION_LABELS})
      AND (
        (j.issue_id = r.issue_from_id AND d.new_value IN ({_ISSUE_KEYS.format(issue="r.issue_to_id")}))
        OR (j.issue_id = r.issue_to_id AND d.new_value IN ({_ISSUE_KEYS.format(issue="r.issue_from_id")}))
      )
    ORDER BY j.created_at DESC, j.id DESC
    LIMIT 1
"""

_IMPORTED_SYSTEM = """
    SELECT sr.source_system FROM issue_source_refs sr
    WHERE sr.issue_id IN (r.issue_from_id, r.issue_to_id)
    ORDER BY sr.id
    LIMIT 1
"""

_BACKFILL_STEPS: tuple[tuple[str, str], ...] = (
    (
        "entity_links",
        "UPDATE entity_links SET origin = 'text'"
        " WHERE origin IS NULL AND kind <> 'typed_link' AND id BETWEEN :lo AND :hi",
    ),
    (
        "entity_links",
        "UPDATE entity_links l SET origin = 'similarity', origin_detail = left(s.model_name, 64),"
        " confirmed_by_id = s.decided_by_id, confirmed_at = s.decided_at, confirmed_channel_unknown = true"
        " FROM entity_links l2 CROSS JOIN LATERAL ("
        + _ACCEPTED_SUGGESTION.format(
            a_issue="l2.source_issue_id",
            a_page="l2.source_wiki_page_id",
            b_issue="l2.target_issue_id",
            b_page="l2.target_wiki_page_id",
        )
        + ") s WHERE l.id = l2.id AND l.origin IS NULL AND l.kind = 'typed_link'"
        " AND l.id BETWEEN :lo AND :hi AND l2.id BETWEEN :lo AND :hi",
    ),
    (
        "issue_relations",
        "UPDATE issue_relations x SET origin = 'similarity', origin_detail = left(s.model_name, 64),"
        " confirmed_by_id = s.decided_by_id, confirmed_at = s.decided_at, confirmed_channel_unknown = true"
        " FROM issue_relations r CROSS JOIN LATERAL ("
        + _ACCEPTED_SUGGESTION.format(a_issue="r.issue_from_id", a_page="NULL", b_issue="r.issue_to_id", b_page="NULL")
        + ") s WHERE x.id = r.id AND x.origin IS NULL AND x.id BETWEEN :lo AND :hi AND r.id BETWEEN :lo AND :hi",
    ),
    (
        "issue_relations",
        "UPDATE issue_relations x SET"
        " origin = CASE WHEN h.api_key_id IS NOT NULL THEN 'agent' ELSE 'unknown' END,"
        " created_by_id = h.user_id, created_via_api_key_id = h.api_key_id,"
        " created_on_behalf_of_id = CASE WHEN h.api_key_id IS NOT NULL AND NOT h.is_service_account"
        " THEN h.user_id END"
        " FROM issue_relations r CROSS JOIN LATERAL (" + _RELATION_JOURNAL + ") h"
        " WHERE x.id = r.id AND x.origin IS NULL AND x.id BETWEEN :lo AND :hi AND r.id BETWEEN :lo AND :hi",
    ),
    (
        "issue_relations",
        "UPDATE issue_relations x SET origin = 'import', origin_detail = left(src.source_system, 64)"
        " FROM issue_relations r CROSS JOIN LATERAL (" + _IMPORTED_SYSTEM + ") src"
        " WHERE x.id = r.id AND x.origin IS NULL AND x.id BETWEEN :lo AND :hi AND r.id BETWEEN :lo AND :hi",
    ),
    (
        "issue_relations",
        "UPDATE issue_relations SET origin = 'unknown' WHERE origin IS NULL AND id BETWEEN :lo AND :hi",
    ),
    ("entity_links", "UPDATE entity_links SET origin = 'unknown' WHERE origin IS NULL AND id BETWEEN :lo AND :hi"),
    ("concept_mentions", "UPDATE concept_mentions SET origin = 'llm' WHERE origin IS NULL AND id BETWEEN :lo AND :hi"),
)


def _origin_check() -> str:
    """The check on ``origin``: the values of this revision, kept apart from the model's on purpose."""
    return "origin IN (" + ", ".join(f"'{origin}'" for origin in _ORIGINS) + ")"


def backfill(connection: Connection, batch: int = _BATCH) -> None:
    """Label every row whose ``origin`` is NULL; rows already labelled are left alone (idempotent)."""
    for table, statement in _BACKFILL_STEPS:
        bounds = connection.execute(sa.text(f"SELECT min(id), max(id) FROM {table}")).one()
        if bounds[0] is None:
            continue
        for lo in range(bounds[0], bounds[1] + 1, batch):
            connection.execute(sa.text(statement), {"lo": lo, "hi": lo + batch - 1})


def _add_provenance(table: str) -> None:
    op.add_column(table, sa.Column("origin", sa.String(12), nullable=True))  # default set after the backfill
    op.add_column(table, sa.Column("origin_detail", sa.String(64), nullable=True))
    for column, target in _FK_COLUMNS:
        op.add_column(
            table,
            sa.Column(column, _KEY_TYPE[target], sa.ForeignKey(f"{target}.id", ondelete="SET NULL"), nullable=True),
        )
        op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))
    op.add_column(table, sa.Column("created_autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column(table, sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        table, sa.Column("confirmed_channel_unknown", sa.Boolean(), nullable=False, server_default=sa.text("false"))
    )


def upgrade() -> None:
    for table in _LINK_TABLES:
        _add_provenance(table)
    op.add_column("concept_mentions", sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True))
    for column, target in (("decided_via_api_key_id", "api_keys"), ("decided_on_behalf_of_id", "users")):
        op.add_column(
            "entity_suggestions",
            sa.Column(column, _KEY_TYPE[target], sa.ForeignKey(f"{target}.id", ondelete="SET NULL"), nullable=True),
        )
        op.create_index(
            f"ix_entity_suggestions_{column}",
            "entity_suggestions",
            [column],
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.add_column(
        "journals",
        sa.Column("on_behalf_of_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index(
        "ix_journals_on_behalf_of_id",
        "journals",
        ["on_behalf_of_id"],
        postgresql_where=sa.text("on_behalf_of_id IS NOT NULL"),
    )

    backfill(op.get_bind())

    for table in _LINK_TABLES:
        op.alter_column(table, "origin", nullable=False, server_default=sa.text("'unknown'"))
        op.create_check_constraint(f"ck_{table}_origin", table, _origin_check())


def downgrade() -> None:
    op.drop_index("ix_journals_on_behalf_of_id", table_name="journals")
    op.drop_column("journals", "on_behalf_of_id")
    for column in ("decided_via_api_key_id", "decided_on_behalf_of_id"):
        op.drop_index(f"ix_entity_suggestions_{column}", table_name="entity_suggestions")
        op.drop_column("entity_suggestions", column)
    op.drop_column("concept_mentions", "rejected_at")
    for table in _LINK_TABLES:
        op.drop_constraint(f"ck_{table}_origin", table, type_="check")
        for column, _target in _FK_COLUMNS:
            op.drop_index(f"ix_{table}_{column}", table_name=table)
            op.drop_column(table, column)
        for column in ("origin", "origin_detail", "created_autonomous", "confirmed_at", "confirmed_channel_unknown"):
            op.drop_column(table, column)
