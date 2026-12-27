"""Issue mirroring follows later changes: link states, when it was turned on, repository renames.

Create Date: 2026-12-27
Revision ID: 0246
Revises: 0235

- ``mirrored_issues.link_state`` may also be ``transferred`` and
  ``deleted_on_forge``.
- The trigger that runs when the Specivo issue is deleted also empties
  ``applied``, which now holds fingerprints of the mirrored text.
- ``repository_integrations.issue_mirror_since``: when mirroring was turned
  on. For repositories that mirror issues now it is the time of the latest
  ``issue_mirror_enabled`` audit row, or the time of this migration when
  there is none (then a change to an older issue does not create it).
- ``repository_integrations.external_repo_named_at``: fills with the next
  deliveries.

Downgrade: a link in one of the new states is ``linked`` again; the rows
without an issue that a transfer left behind count as ``issue_deleted``, so
the old forge issue is not created again.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0246"
down_revision = "0235"
branch_labels = None
depends_on = None

_STATE_CHECK = "ck_mirrored_issues_link_state"
_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION mirrored_issues_issue_deleted() RETURNS trigger AS $$
BEGIN
    NEW.reporter_login := NULL;
    NEW.reporter_association := NULL;
    NEW.external_url := NULL;
    NEW.link_state := 'issue_deleted';
    {applied}
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""


def upgrade() -> None:
    op.drop_constraint(_STATE_CHECK, "mirrored_issues", type_="check")
    op.create_check_constraint(
        _STATE_CHECK,
        "mirrored_issues",
        "link_state IN ('linked', 'issue_deleted', 'transferred', 'deleted_on_forge')",
    )
    op.execute(_TRIGGER_FUNCTION.format(applied="NEW.applied := '{}'::jsonb;"))

    op.add_column(
        "repository_integrations", sa.Column("external_repo_named_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "repository_integrations", sa.Column("issue_mirror_since", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("repository_integrations", sa.Column("configured_repo_name", sa.String(255), nullable=True))
    op.execute(
        """
        UPDATE repository_integrations i
        SET issue_mirror_since = COALESCE(
            (SELECT max(a.created_at) FROM security_audit_logs a
             WHERE a.event_type = 'issue_mirror_enabled'
               AND a.resource_type = 'repository_integration' AND a.resource_id = i.id),
            now())
        WHERE i.settings -> 'issue_mirror' ->> 'enabled' = 'true'
        """
    )


def downgrade() -> None:
    op.drop_column("repository_integrations", "configured_repo_name")
    op.drop_column("repository_integrations", "issue_mirror_since")
    op.drop_column("repository_integrations", "external_repo_named_at")

    op.execute(_TRIGGER_FUNCTION.format(applied=""))
    op.execute(
        "UPDATE mirrored_issues SET link_state = CASE WHEN issue_id IS NULL THEN 'issue_deleted' ELSE 'linked' END "
        "WHERE link_state IN ('transferred', 'deleted_on_forge')"
    )
    op.execute("UPDATE mirrored_issues SET applied = '{}'::jsonb WHERE applied <> '{}'::jsonb")
    op.drop_constraint(_STATE_CHECK, "mirrored_issues", type_="check")
    op.create_check_constraint(_STATE_CHECK, "mirrored_issues", "link_state IN ('linked', 'issue_deleted')")
