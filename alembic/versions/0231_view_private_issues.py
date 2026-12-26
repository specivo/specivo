"""The ``view_private_issues`` permission: members of a role holding it see private issues they do not own.

Create Date: 2026-12-26
Revision ID: 0231
Revises: 0230

Granted to the built-in Manager role only (``name = 'Manager'`` on a custom
row, as migration 0063 finds it). A Manager with Full access (``*``) holds it
already and is left alone; a Manager whose permissions an administrator
listed one by one gets the key added, when it holds ``view_issues`` (the
permission works only together with it). No other role changes, so nobody
else sees more than before; an administrator ticks it for other roles in
Administration > Roles.

The downgrade removes ``view_private_issues`` from every role.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0231"
down_revision = "0230"
branch_labels = None
depends_on = None

_PERMISSION = "view_private_issues"


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE roles SET permissions = permissions || jsonb_build_array(CAST(:permission AS text)) "
            "WHERE name = 'Manager' AND builtin = 0 "
            "AND NOT jsonb_exists(permissions, '*') "
            "AND jsonb_exists(permissions, 'view_issues') "
            "AND NOT jsonb_exists(permissions, CAST(:permission AS text))"
        ).bindparams(permission=_PERMISSION)
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE roles SET permissions = permissions - CAST(:permission AS text) "
            "WHERE jsonb_exists(permissions, CAST(:permission AS text))"
        ).bindparams(permission=_PERMISSION)
    )
