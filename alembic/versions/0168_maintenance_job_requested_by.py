"""Record who started a maintenance job run, and with which options.

Revision ID: 0168
Revises: 0167

- ``maintenance_jobs.requested_by_id``: the account that asked for the run (no
  value for a run the instance started itself: the self-starting backfills, a
  command-line run). A foreign key that is cleared when the account is deleted;
  the audit row of the request keeps the id.
- ``maintenance_jobs.run_options``: the choices the run was asked with
  (``restart``, ``force``), which ``params`` does not hold (``params`` decides
  whether a run resumes; these do not).

Both are set by every start of a run, a resume included. Existing rows keep
``NULL`` and ``{}``: who started them was never recorded.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0168"
down_revision = "0167"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("maintenance_jobs", sa.Column("requested_by_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_maintenance_jobs_requested_by_id_users",
        "maintenance_jobs",
        "users",
        ["requested_by_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "maintenance_jobs",
        sa.Column("run_options", postgresql.JSONB(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("maintenance_jobs", "run_options")
    op.drop_constraint("fk_maintenance_jobs_requested_by_id_users", "maintenance_jobs", type_="foreignkey")
    op.drop_column("maintenance_jobs", "requested_by_id")
