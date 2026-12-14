"""Index text links by target and id, so a capped neighbour read stops after its limit.

Create Date: 2026-12-14
Revision ID: 0143
Revises: 0142

A link graph read takes the text links that point at an issue or wiki page
oldest first, at most its limit (``entity_link_neighbours``). With an index on
the target alone, an issue mentioned tens of thousands of times had every one
of those links fetched and sorted before the first fifty were kept. The
indexes on ``(target_issue_id, id)`` and ``(target_wiki_page_id, id)`` hand
them over in order, so the read stops as soon as it has enough rows the
reader may see. They replace the single-column ones, which they cover
(lookups by target, and the ``SET NULL`` when a target is deleted).

Upgrade builds both new indexes first and drops the old ones last, so the
``ACCESS EXCLUSIVE`` lock of the drops comes at the end. Building takes a
``SHARE`` lock (links can be read, not written); the drops block reads too.
All pending migrations run in one transaction (``alembic/env.py``), so both
locks are held until the whole upgrade commits. Budget about a minute per ten
million links. Downgrade restores the single-column indexes the same way.
"""

from alembic import op

revision = "0143"
down_revision = "0142"
branch_labels = None
depends_on = None

_TARGETS = ("target_issue_id", "target_wiki_page_id")


def upgrade() -> None:
    for column in _TARGETS:
        op.create_index(f"ix_entity_links_{column}_id", "entity_links", [column, "id"])
    for column in _TARGETS:
        op.drop_index(f"ix_entity_links_{column}", table_name="entity_links")


def downgrade() -> None:
    for column in _TARGETS:
        op.create_index(f"ix_entity_links_{column}", "entity_links", [column])
    for column in _TARGETS:
        op.drop_index(f"ix_entity_links_{column}_id", table_name="entity_links")
