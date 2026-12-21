"""Record the agent session a history entry, wiki version or issue was written in, and a wiki version's person.

A nullable ``agent_session_id`` on ``journals``, ``wiki_contents`` and
``issues``: the connection window (``agent_sessions.id``) of the API key call
that wrote the row, stamped on insert from the acting principal. The evidence
trail reads that session's audit rows before the write. A plain integer, as on
``security_audit_logs``: no foreign key (the audit rows outlive the session row,
and so does the trail) and no index (every read starts from the written row).

``wiki_contents.on_behalf_of_id``: the person an agent wrote a wiki version
for, stamped on insert like the same column of ``journals`` (foreign key to
``users``, ``ON DELETE SET NULL``, no index: users are never deleted and no
read starts from it). The evidence trail shows a version's trail to that
person, never to whoever the agent works for after an administrator moves it.

Adding a nullable column without a default rewrites nothing. Older rows keep
NULL: nothing recorded the session they were written in (or the person), so
they have no trail. The downgrade drops the columns and their values.

Revision ID: 0172
Revises: 0171
"""

import sqlalchemy as sa

from alembic import op

revision = "0172"
down_revision = "0171"
branch_labels = None
depends_on = None

TABLES = ("journals", "wiki_contents", "issues")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("agent_session_id", sa.Integer(), nullable=True))
    op.add_column(
        "wiki_contents",
        sa.Column(
            "on_behalf_of_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("wiki_contents", "on_behalf_of_id")
    for table in reversed(TABLES):
        op.drop_column(table, "agent_session_id")
