"""The ``view_private_issues`` permission: members of a role holding it see private issues they do not own.

Create Date: 2026-12-26
Revision ID: 0231
Revises: 0230

Granted to the built-in Manager role only (``name = 'Manager'`` on a custom
row, as migration 0063 finds it). A Manager with Full access (``*``) holds it
already and is left alone; a Manager whose permissions an administrator
listed one by one gets the key added, when it holds ``view_issues`` (the
permission works only together with it). No other role row changes; an
administrator ticks it for other roles in Administration > Roles.

Every role with Full access holds the new permission as it holds every
permission, so its members now see other people's private issues. The
upgrade logs the names of the Full access roles other than Manager, and the
service accounts (``$git`` among them) whose memberships hold one, so an
operator can replace Full access with an explicit list where that is not
wanted.

The downgrade removes ``view_private_issues`` from every role.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa

from alembic import op

revision = "0231"
down_revision = "0230"
branch_labels = None
depends_on = None

_PERMISSION = "view_private_issues"

logger = logging.getLogger("alembic.runtime.migration")

_FULL_ACCESS_ROLES = sa.text(
    "SELECT name FROM roles WHERE jsonb_exists(permissions, '*') AND NOT (name = 'Manager' AND builtin = 0) "
    "ORDER BY name"
)
# Memberships held directly or through a user group.
_FULL_ACCESS_ACCOUNTS = sa.text(
    "SELECT DISTINCT u.login FROM users u "
    "JOIN members m ON m.user_id = u.id "
    "OR m.group_id IN (SELECT g.group_id FROM user_group_members g WHERE g.user_id = u.id) "
    "JOIN member_roles mr ON mr.member_id = m.id "
    "JOIN roles r ON r.id = mr.role_id "
    "WHERE u.is_service_account AND jsonb_exists(r.permissions, '*') ORDER BY u.login"
)


def _log_full_access() -> None:
    bind = op.get_bind()
    roles = list(bind.execute(_FULL_ACCESS_ROLES).scalars())
    accounts = list(bind.execute(_FULL_ACCESS_ACCOUNTS).scalars())
    if roles:
        logger.warning("view_private_issues: roles with Full access other than Manager also hold it: %s", roles)
    if accounts:
        logger.warning("view_private_issues: service accounts holding a Full access role: %s", accounts)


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
    _log_full_access()


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE roles SET permissions = permissions - CAST(:permission AS text) "
            "WHERE jsonb_exists(permissions, CAST(:permission AS text))"
        ).bindparams(permission=_PERMISSION)
    )
