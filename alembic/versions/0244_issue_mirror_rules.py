"""Rules and filters of the issue mirror: nothing to change on the way up.

Create Date: 2026-12-27
Revision ID: 0244
Revises: 0242

The rules, the filters and the milestone switch are keys of the stored
``issue_mirror`` settings with defaults, and what the mirror remembers of an
issue is in ``mirrored_issues.applied``. Settings saved before read as "no
rules", and an issue mirrored before learns the rest with its next change.

Downgrade: the older code refuses settings it does not know, so they leave
the stored settings. The values rules gave to issues stay. What the older
code does not read in ``applied`` goes, so that an upgrade starts afresh.
"""

from __future__ import annotations

from alembic import op

revision = "0244"
down_revision = "0242"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    op.execute(
        "UPDATE repository_integrations SET settings = "
        "settings #- '{issue_mirror,rules}' #- '{issue_mirror,filters}' #- '{issue_mirror,milestones}' "
        "WHERE jsonb_typeof(settings -> 'issue_mirror') = 'object'"
    )
    op.execute(
        "UPDATE mirrored_issues SET applied = applied - '{seen,tags,bot,private}'::text[] "
        "#- '{taken,tracker}' #- '{taken,priority}' #- '{taken,status}' #- '{taken,assignee}' #- '{taken,version}' "
        "#- '{latest,tracker}' #- '{latest,priority}' #- '{latest,status}' #- '{latest,assignee}' #- '{latest,version}' "
        "WHERE applied ?| '{taken,latest,seen,tags,bot,private}'::text[]"
    )
