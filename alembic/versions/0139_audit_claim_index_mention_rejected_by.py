"""Index the audit throttle's claim lookup; concept mentions record who rejected them.

Create Date: 2026-12-13
Revision ID: 0139
Revises: 0138

- ``ix_security_audit_throttle_claim``: a partial expression index
  ``((details ->> 'throttle_claim')) WHERE details ? 'throttle_claim'`` on
  ``security_audit_logs``. The throttle sweep looks up the rows that name its
  unsettled claims; without the index it read every row of the time range
  (only the BRIN on ``created_at`` helped). Created on the partitioned
  parent, so every monthly partition (and the default one) gets it, as
  0078 does; only the few rows that carry a claim are in it.
- ``concept_mentions.rejected_by_id``, ``rejected_via_api_key_id``,
  ``rejected_on_behalf_of_id`` (nullable, ``ON DELETE SET NULL``, each with a
  partial index), as the ``confirmed_*`` columns: who rejected a mention,
  through which key, and for whom.

Upgrade backfills them for mentions rejected before: from the latest
``link_rejected`` audit row of the mention (``resource_type =
'concept_mention'``), its user, ``details.api_key_id`` and
``details.on_behalf_of``, where those accounts and keys still exist. A
mention with no such row (the audit row was pruned) stays without a
rejecter. Nothing needs to be run after it.

Downgrade drops the columns (who rejected is lost; the rejection stays) and
the index.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0139"
down_revision = "0138"
branch_labels = None
depends_on = None

_CLAIM_INDEX = "ix_security_audit_throttle_claim"
#: Column types as the referenced ids (``api_keys.id`` is a bigint), as 0103 adds the ``confirmed_*`` columns.
_KEY_TYPE = {"users": sa.Integer, "api_keys": sa.BigInteger}
_REJECTED = (
    ("rejected_by_id", "users"),
    ("rejected_via_api_key_id", "api_keys"),
    ("rejected_on_behalf_of_id", "users"),
)

# The latest link_rejected row of each rejected mention names who rejected it; ids that point at nothing
# any more are left NULL (the foreign keys would refuse them).
_BACKFILL = """
UPDATE concept_mentions AS m
   SET rejected_by_id = (SELECT id FROM users WHERE id = src.user_id),
       rejected_via_api_key_id = (SELECT id FROM api_keys WHERE id = src.api_key_id),
       rejected_on_behalf_of_id = CASE WHEN src.api_key_id IS NULL THEN NULL
                                       ELSE (SELECT id FROM users WHERE id = src.on_behalf_of) END
  FROM (
        SELECT DISTINCT ON (a.resource_id)
               a.resource_id,
               a.user_id,
               CASE WHEN jsonb_typeof(a.details -> 'api_key_id') = 'number'
                    THEN (a.details ->> 'api_key_id')::bigint END AS api_key_id,
               CASE WHEN jsonb_typeof(a.details -> 'on_behalf_of') = 'number'
                    THEN (a.details ->> 'on_behalf_of')::integer END AS on_behalf_of
          FROM security_audit_logs AS a
         WHERE a.event_type = 'link_rejected'
           AND a.resource_type = 'concept_mention'
         ORDER BY a.resource_id, a.created_at DESC, a.id DESC
       ) AS src
 WHERE m.id = src.resource_id
   AND m.rejected_at IS NOT NULL
"""


def upgrade() -> None:
    op.create_index(
        _CLAIM_INDEX,
        "security_audit_logs",
        [sa.text("(details ->> 'throttle_claim')")],
        unique=False,
        postgresql_where=sa.text("details ? 'throttle_claim'"),
    )
    for column, table in _REJECTED:
        op.add_column("concept_mentions", sa.Column(column, _KEY_TYPE[table](), nullable=True))
        op.create_foreign_key(
            f"fk_concept_mentions_{column}", "concept_mentions", table, [column], ["id"], ondelete="SET NULL"
        )
        op.create_index(
            f"ix_concept_mentions_{column}",
            "concept_mentions",
            [column],
            unique=False,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.execute(_BACKFILL)


def downgrade() -> None:
    for column, _table in reversed(_REJECTED):
        op.drop_index(f"ix_concept_mentions_{column}", table_name="concept_mentions")
        op.drop_constraint(f"fk_concept_mentions_{column}", "concept_mentions", type_="foreignkey")
        op.drop_column("concept_mentions", column)
    op.drop_index(_CLAIM_INDEX, table_name="security_audit_logs")
