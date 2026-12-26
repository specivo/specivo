"""GitHub issue mirroring: the link table, bounded delivery retries, repository ids, the Issue mirror role.

- ``mirrored_issues``: one row per forge issue mirrored into a project, unique
  on ``(project_id, provider, host, external_id)``; ``issue_id`` unique where
  set. ``issue_id`` and ``integration_id`` are ``ON DELETE SET NULL``, so the
  row outlives a deleted issue (no second copy on a redelivery) and a
  disconnected repository (reconnecting finds the old links).
  ``trg_mirrored_issues_issue_deleted`` clears the reporter and the URL and
  sets ``link_state = 'issue_deleted'`` when the issue goes.
- ``repository_integrations.external_repo_id`` (the forge's repository id,
  from the first verified ping or issues delivery) and
  ``external_repo_private`` (``repository.private`` of the latest verified
  delivery). Both start empty: they fill with the next deliveries.
- ``repository_deliveries.attempts``, ``next_attempt_at`` and ``reason``:
  bounded retries for every delivery kind. Accepted rows get
  ``next_attempt_at = received_at + 300 s``, so the sweeper picks up what is
  waiting now. The partial index ``(next_attempt_at) WHERE status =
  'accepted'`` replaces ``ix_repository_deliveries_accepted_received``.
- The system role "Issue mirror" (``system_key = 'issue_mirror'``,
  ``view_issues`` and ``add_issues``), held by ``$git`` while a repository
  mirrors issues. The Automation role does not change. If a role of that name
  exists already, the new one is called "Issue mirror (system)".

Downgrade drops all of it; ``$git`` memberships that held only the Issue
mirror role are removed with the role, ``new_issue`` notifications go, and
waiting ``issues`` deliveries are ignored without their payload.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0232"
down_revision = "0231"
branch_labels = None
depends_on = None

_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION mirrored_issues_issue_deleted() RETURNS trigger AS $$
BEGIN
    NEW.reporter_login := NULL;
    NEW.reporter_association := NULL;
    NEW.external_url := NULL;
    NEW.link_state := 'issue_deleted';
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

_TRIGGER = """
CREATE TRIGGER trg_mirrored_issues_issue_deleted
BEFORE UPDATE OF issue_id ON mirrored_issues
FOR EACH ROW
WHEN (OLD.issue_id IS NOT NULL AND NEW.issue_id IS NULL)
EXECUTE FUNCTION mirrored_issues_issue_deleted()
"""


def _mirrored_issues() -> None:
    op.create_table(
        "mirrored_issues",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("projects.id", ondelete="CASCADE", name="fk_mirrored_issues_project_id"),
            nullable=False,
        ),
        sa.Column(
            "integration_id",
            sa.Integer(),
            sa.ForeignKey(
                "repository_integrations.id", ondelete="SET NULL", name="fk_mirrored_issues_integration_id"
            ),
            nullable=True,
        ),
        sa.Column(
            "issue_id",
            sa.Integer(),
            sa.ForeignKey("issues.id", ondelete="SET NULL", name="fk_mirrored_issues_issue_id"),
            nullable=True,
        ),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("host", sa.String(255), nullable=False),
        sa.Column("external_repo_id", sa.String(64), nullable=True),
        sa.Column("external_id", sa.String(64), nullable=False),
        sa.Column("external_number", sa.Integer(), nullable=False),
        sa.Column("repo_full_name", sa.String(255), nullable=False),
        sa.Column("external_url", sa.String(2048), nullable=True),
        sa.Column("reporter_login", sa.String(64), nullable=True),
        sa.Column("reporter_association", sa.String(40), nullable=True),
        sa.Column("external_state", sa.String(20), nullable=True),
        sa.Column("provider_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("applied", JSONB(), nullable=False, server_default="{}"),
        sa.Column("link_state", sa.String(20), nullable=False, server_default="linked"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("link_state IN ('linked', 'issue_deleted')", name="ck_mirrored_issues_link_state"),
    )
    op.create_index(
        "uq_mirrored_issues_project_external",
        "mirrored_issues",
        ["project_id", "provider", "host", "external_id"],
        unique=True,
    )
    op.create_index(
        "uq_mirrored_issues_issue_id",
        "mirrored_issues",
        ["issue_id"],
        unique=True,
        postgresql_where=sa.text("issue_id IS NOT NULL"),
    )
    op.create_index("ix_mirrored_issues_integration_id", "mirrored_issues", ["integration_id"])
    op.execute(_TRIGGER_FUNCTION)
    op.execute(_TRIGGER)


def _issue_mirror_role() -> None:
    op.drop_constraint("ck_roles_system_key", "roles", type_="check")
    op.create_check_constraint(
        "ck_roles_system_key", "roles", "system_key IS NULL OR system_key IN ('automation', 'issue_mirror')"
    )
    op.execute(
        """
        INSERT INTO roles (
            name, position, assignable, builtin, system_key, permissions,
            issues_visibility, users_visibility, time_entries_visibility, settings
        )
        SELECT CASE WHEN EXISTS (SELECT 1 FROM roles WHERE lower(name) = 'issue mirror')
                    THEN 'Issue mirror (system)' ELSE 'Issue mirror' END,
               COALESCE(MAX(position), 0) + 1, false, 0, 'issue_mirror',
               '["view_issues", "add_issues"]'::jsonb,
               'own', 'members_of_visible_projects', 'own', '{}'::jsonb
        FROM roles
        WHERE NOT EXISTS (SELECT 1 FROM roles WHERE system_key = 'issue_mirror')
        """
    )


def upgrade() -> None:
    _mirrored_issues()

    op.add_column("repository_integrations", sa.Column("external_repo_id", sa.String(64), nullable=True))
    op.add_column("repository_integrations", sa.Column("external_repo_private", sa.Boolean(), nullable=True))

    op.add_column(
        "repository_deliveries", sa.Column("attempts", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column("repository_deliveries", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("repository_deliveries", sa.Column("reason", sa.String(40), nullable=True))
    op.execute(
        "UPDATE repository_deliveries SET next_attempt_at = received_at + interval '300 seconds' "
        "WHERE status = 'accepted'"
    )
    op.drop_index("ix_repository_deliveries_accepted_received", table_name="repository_deliveries")
    op.create_index(
        "ix_repository_deliveries_accepted_next_attempt",
        "repository_deliveries",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'accepted'"),
    )

    _issue_mirror_role()


def downgrade() -> None:
    # The older code knows neither the kind nor the reason.
    op.execute("DELETE FROM notifications WHERE kind = 'new_issue' OR reason = 'mirrored'")
    # The older code cannot process issues deliveries: they end, without the outsider's text.
    op.execute(
        "UPDATE repository_deliveries SET status = 'ignored', payload = NULL, processed_at = now() "
        "WHERE event = 'issues' AND status = 'accepted'"
    )
    op.execute(
        """
        DELETE FROM member_roles
        WHERE role_id IN (SELECT id FROM roles WHERE system_key = 'issue_mirror')
        """
    )
    op.execute(
        """
        DELETE FROM members m
        USING users u
        WHERE m.user_id = u.id AND u.login = '$git'
          AND NOT EXISTS (SELECT 1 FROM member_roles mr WHERE mr.member_id = m.id)
        """
    )
    op.execute("DELETE FROM roles WHERE system_key = 'issue_mirror'")
    op.drop_constraint("ck_roles_system_key", "roles", type_="check")
    op.create_check_constraint("ck_roles_system_key", "roles", "system_key IS NULL OR system_key IN ('automation')")

    op.drop_index("ix_repository_deliveries_accepted_next_attempt", table_name="repository_deliveries")
    op.create_index(
        "ix_repository_deliveries_accepted_received",
        "repository_deliveries",
        ["received_at"],
        postgresql_where=sa.text("status = 'accepted'"),
    )
    op.drop_column("repository_deliveries", "reason")
    op.drop_column("repository_deliveries", "next_attempt_at")
    op.drop_column("repository_deliveries", "attempts")

    op.drop_column("repository_integrations", "external_repo_private")
    op.drop_column("repository_integrations", "external_repo_id")

    op.execute("DROP TRIGGER IF EXISTS trg_mirrored_issues_issue_deleted ON mirrored_issues")
    op.drop_table("mirrored_issues")
    op.execute("DROP FUNCTION IF EXISTS mirrored_issues_issue_deleted()")
