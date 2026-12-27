"""Clients: the organisations projects work for, their projects, and whose people external participants are.

Create Date: 2026-12-27
Revision ID: 0245
Revises: 0244

- ``clients``: a name (unique in any case), a key for URLs (unique, never given
  to another client) and notes.
- ``client_projects``: which projects a client is worked for in. ``dedicated``
  says the project exists for that client alone, so a project has at most one
  such client.
- ``external_participants.client_id``: the client a person belongs to. Nothing
  is made from the free text ``organisation``, which stays as it is.

``conv.conversations.client_id`` exists since 0237 and ``conv.connect_codes.client_id``
since 0238; neither has a foreign key. This step changes only ``public``, so a
downgrade leaves the ids there. They name nobody then, and an upgrade starts
the ids of ``clients`` after them, so a new client never gets an old one's chats.

Downgrade drops both tables and the column and takes ``manage_clients`` from
the roles that list it.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0245"
down_revision = "0244"
branch_labels = None
depends_on = None

_PERMISSION = "manage_clients"


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
        for name in ("created_at", "updated_at")
    ]


def upgrade() -> None:
    op.create_table(
        "clients",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lock_version", sa.Integer(), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("key", name="uq_clients_key"),
        sa.CheckConstraint("length(btrim(name)) > 0", name="ck_clients_name"),
    )
    op.execute(
        "SELECT setval(pg_get_serial_sequence('clients', 'id'), 1 + greatest("
        "(SELECT coalesce(max(client_id), 0) FROM conv.conversations),"
        " (SELECT coalesce(max(client_id), 0) FROM conv.connect_codes)), false)"
    )
    op.create_index("uq_clients_name", "clients", [sa.text("lower(name)")], unique=True)
    op.create_table(
        "client_projects",
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("dedicated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_index("ix_client_projects_project_id", "client_projects", ["project_id"])
    op.create_index(
        "uq_client_projects_dedicated",
        "client_projects",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("dedicated"),
    )
    op.add_column(
        "external_participants",
        sa.Column(
            "client_id",
            sa.Integer(),
            sa.ForeignKey("clients.id", name="external_participants_client_id_fkey", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_external_participants_client_id",
        "external_participants",
        ["client_id"],
        postgresql_where=sa.text("client_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_external_participants_client_id", table_name="external_participants")
    op.drop_column("external_participants", "client_id")
    op.drop_table("client_projects")
    op.drop_table("clients")
    op.execute(
        sa.text(
            "UPDATE roles SET permissions = permissions - CAST(:permission AS text)"
            " WHERE jsonb_exists(permissions, CAST(:permission AS text))"
        ).bindparams(permission=_PERMISSION)
    )
