"""Clients get a home project, whose client managers alone may change them.

Create Date: 2026-12-27
Revision ID: 0248
Revises: 0247

``clients.home_project_id``: one of the client's projects. A client that exists
already gets its only project; of several, the one with the lowest id, since
nothing says where it was made. NULL (a client without a project, or whose home
project is deleted) leaves it to administrators.

Downgrade drops the column: every project of a client may change it again.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0248"
down_revision = "0247"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column(
            "home_project_id",
            sa.Integer(),
            sa.ForeignKey("projects.id", name="clients_home_project_id_fkey", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.execute(
        "UPDATE clients c SET home_project_id ="
        " (SELECT min(l.project_id) FROM client_projects l WHERE l.client_id = c.id)"
    )
    op.create_index("ix_clients_home_project_id", "clients", ["home_project_id"])


def downgrade() -> None:
    op.drop_index("ix_clients_home_project_id", table_name="clients")
    op.drop_column("clients", "home_project_id")
