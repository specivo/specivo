"""Conversations: the project module, its permissions and the Conversation bot role.

Create Date: 2026-12-27
Revision ID: 0236
Revises: 0235

- The module ``conversations`` is switched on in every project, as it is for a
  new one.
- Ordinary custom roles that hold ``view_issues`` get ``view_conversations``;
  those that hold ``manage_meetings`` get ``manage_conversations`` (with
  ``view_conversations``, which it requires). Roles with ``*`` hold both
  already. The system roles, the builtin Non member role and the anonymous
  permissions of a project get neither.
- The system role "Conversation bot" (``system_key = 'conversation_bot'``)
  holds ``ingest_conversations`` only: a bot's service account sends messages
  and reads nothing. If a role of that name exists already, the new one is
  called "Conversation bot (system)".

Downgrade removes the role (its workflow rows go by cascade; a membership that
held only this role goes too, as a membership without a role grants nothing),
the four permission keys from every role and the module rows.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0236"
down_revision = "0235"
branch_labels = None
depends_on = None

_PERMISSIONS = ("view_conversations", "manage_conversations", "ingest_conversations", "delete_conversations")


def _system_key_check(keys: str) -> None:
    op.drop_constraint("ck_roles_system_key", "roles", type_="check")
    op.create_check_constraint("ck_roles_system_key", "roles", f"system_key IS NULL OR system_key IN ({keys})")


def _grant(permissions: tuple[str, ...], having: str) -> None:
    for permission in permissions:
        op.execute(
            sa.text(
                """
                UPDATE roles
                   SET permissions = permissions || jsonb_build_array(CAST(:permission AS text))
                 WHERE builtin = 0
                   AND system_key IS NULL
                   AND permissions @> jsonb_build_array(CAST(:having AS text))
                   AND NOT (permissions @> jsonb_build_array(CAST(:permission AS text)))
                   AND NOT (permissions @> '["*"]'::jsonb)
                """
            ).bindparams(permission=permission, having=having)
        )


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO enabled_modules (project_id, name)
        SELECT p.id, 'conversations' FROM projects p
         WHERE NOT EXISTS (
               SELECT 1 FROM enabled_modules m WHERE m.project_id = p.id AND m.name = 'conversations'
         )
        """
    )
    _grant(("view_conversations",), "view_issues")
    _grant(("view_conversations", "manage_conversations"), "manage_meetings")

    _system_key_check("'automation', 'issue_mirror', 'conversation_bot'")
    op.execute(
        """
        INSERT INTO roles (
            name, position, assignable, builtin, system_key, permissions,
            issues_visibility, users_visibility, time_entries_visibility, settings
        )
        SELECT CASE WHEN EXISTS (SELECT 1 FROM roles WHERE lower(name) = 'conversation bot')
                    THEN 'Conversation bot (system)' ELSE 'Conversation bot' END,
               COALESCE(MAX(position), 0) + 1, false, 0, 'conversation_bot',
               '["ingest_conversations"]'::jsonb,
               'own', 'members_of_visible_projects', 'own', '{}'::jsonb
        FROM roles
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM members m
         WHERE EXISTS (SELECT 1 FROM member_roles mr JOIN roles r ON r.id = mr.role_id
                        WHERE mr.member_id = m.id AND r.system_key = 'conversation_bot')
           AND NOT EXISTS (SELECT 1 FROM member_roles mr JOIN roles r ON r.id = mr.role_id
                            WHERE mr.member_id = m.id AND r.system_key IS DISTINCT FROM 'conversation_bot')
        """
    )
    op.execute("DELETE FROM member_roles WHERE role_id IN (SELECT id FROM roles WHERE system_key = 'conversation_bot')")
    op.execute("DELETE FROM roles WHERE system_key = 'conversation_bot'")
    _system_key_check("'automation', 'issue_mirror'")

    for permission in _PERMISSIONS:
        op.execute(
            sa.text("UPDATE roles SET permissions = permissions - CAST(:permission AS text)").bindparams(
                permission=permission
            )
        )
    op.execute("DELETE FROM enabled_modules WHERE name = 'conversations'")
