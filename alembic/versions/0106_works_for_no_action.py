"""An agent's person cannot be deleted from under it: ``users.works_for_id`` ``ON DELETE NO ACTION``.

Create Date: 2026-12-02
Revision ID: 0106
Revises: 0105

``fk_users_works_for_id`` was ``ON DELETE SET NULL``: deleting the person a
service account works for would have cleared ``works_for_id`` and made the
agent autonomous, acting with its own rights and stamping its writes as
autonomous. The foreign key now refuses the delete instead (``NO ACTION``,
checked at the end of the statement, so the agent and its person can still go
in one statement). An administrator reassigns the agent or makes it
autonomous first; the agent never becomes autonomous by accident.

No data changes: every ``works_for_id`` already names an existing user. The
downgrade restores ``SET NULL``.
"""

from __future__ import annotations

from alembic import op

revision = "0106"
down_revision = "0105"
branch_labels = None
depends_on = None

_FK = "fk_users_works_for_id"


def upgrade() -> None:
    op.drop_constraint(_FK, "users", type_="foreignkey")
    # No ``ondelete``: PostgreSQL's default, NO ACTION, as the model declares it.
    op.create_foreign_key(_FK, "users", "users", ["works_for_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint(_FK, "users", type_="foreignkey")
    op.create_foreign_key(_FK, "users", "users", ["works_for_id"], ["id"], ondelete="SET NULL")
