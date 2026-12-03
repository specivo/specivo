"""Meetings core: meetings, participants, external participants, meeting links, the module and its permissions.

Create Date: 2026-12-01
Revision ID: 0104
Revises: 0103

Adds:

- ``projects.meeting_sequence``, the counter of meeting numbers;
- ``meetings`` (numbered per project; ``series_id``, ``occurrence_at``, the
  media and verification columns stay empty until later revisions use them;
  ``conversation_id`` names the meeting's conversation in schema ``conv``,
  created by 0105, as a plain unique column: no foreign key crosses the
  schemas; ``transcript_warning_counts`` holds the transcript parser's
  warning counts),
  ``external_participants``, ``meeting_participants`` and ``meeting_links``,
  the last three with the provenance columns of link provenance (0103);
- ``notifications.meeting_id`` for notifications about a meeting (kind
  ``meeting``), never set together with ``issue_id``.

Upgrades existing data:

- the ``meetings`` module is enabled on every existing project;
- ``view_meetings`` is added to every custom role (``builtin = 0``) that has
  ``view_issues``, and ``view_meetings`` plus ``manage_meetings`` to every
  custom role that has ``manage_wiki``. Roles with ``*`` already have them.
  The builtin Non member and Anonymous roles get nothing: meetings are for
  members. ``delete_meetings`` goes to no role (``*`` holds it).

The downgrade deletes the meeting notifications, drops the tables and the
columns, deletes the module rows and removes the three permission keys from
``roles.permissions``.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None

_ORIGINS = ("person", "agent", "text", "rule", "similarity", "llm", "import", "unknown")
_PROVENANCE_FKS: tuple[tuple[str, str], ...] = (
    ("created_by_id", "users"),
    ("created_via_api_key_id", "api_keys"),
    ("created_agent_session_id", "agent_sessions"),
    ("created_on_behalf_of_id", "users"),
    ("confirmed_by_id", "users"),
    ("confirmed_via_api_key_id", "api_keys"),
    ("confirmed_on_behalf_of_id", "users"),
)
_KEY_TYPE = {"users": sa.Integer, "api_keys": sa.BigInteger, "agent_sessions": sa.Integer}
_MEETING_OPTIONAL_FKS = (
    "fixed_version_id",
    "sprint_id",
    "media_attachment_id",
    "media_deleted_by_id",
    "verified_by_id",
    "author_id",
)
_PERMISSIONS = ("view_meetings", "manage_meetings", "delete_meetings")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _provenance_columns() -> list[sa.Column]:
    columns: list[sa.Column] = [
        sa.Column("origin", sa.String(12), nullable=False, server_default=sa.text("'unknown'")),
        sa.Column("origin_detail", sa.String(64), nullable=True),
    ]
    for column, target in _PROVENANCE_FKS:
        columns.append(
            sa.Column(column, _KEY_TYPE[target](), sa.ForeignKey(f"{target}.id", ondelete="SET NULL"), nullable=True)
        )
    columns += [
        sa.Column("created_autonomous", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_channel_unknown", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    ]
    return columns


def _provenance_indexes(table: str) -> None:
    op.create_check_constraint(f"ck_{table}_origin", table, _in("origin", _ORIGINS))
    for column, _target in _PROVENANCE_FKS:
        op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


def _create_meetings() -> None:
    op.create_table(
        "meetings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("series_id", sa.Integer(), nullable=True),
        sa.Column("occurrence_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("timezone", sa.String(64), nullable=False, server_default=sa.text("'UTC'")),
        sa.Column("location", sa.String(500), nullable=True),
        sa.Column("status", sa.String(12), nullable=False, server_default=sa.text("'scheduled'")),
        sa.Column("transcript_status", sa.String(12), nullable=False, server_default=sa.text("'none'")),
        sa.Column("visibility", sa.String(12), nullable=False, server_default=sa.text("'project'")),
        sa.Column("agenda", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("fixed_version_id", sa.Integer(), sa.ForeignKey("versions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sprint_id", sa.Integer(), sa.ForeignKey("sprints.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "media_attachment_id", sa.Integer(), sa.ForeignKey("attachments.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("media_url", sa.String(2000), nullable=True),
        sa.Column("media_offset_ms", sa.Integer(), nullable=True),
        sa.Column("media_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("media_deleted_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("verified_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("conversation_id", sa.BigInteger(), nullable=False),
        sa.Column("transcript_warning_counts", JSONB(), nullable=True),
        sa.Column("lock_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("project_id", "number", name="uq_meetings_project_number"),
        sa.UniqueConstraint("conversation_id", name="uq_meetings_conversation_id"),
        sa.CheckConstraint(_in("status", ("scheduled", "held", "cancelled")), name="ck_meetings_status"),
        sa.CheckConstraint(
            _in("transcript_status", ("none", "imported", "verified")), name="ck_meetings_transcript_status"
        ),
        sa.CheckConstraint(_in("visibility", ("project", "participants")), name="ck_meetings_visibility"),
        sa.CheckConstraint("ends_at IS NULL OR ends_at >= starts_at", name="ck_meetings_times"),
        sa.CheckConstraint("number > 0", name="ck_meetings_number"),
    )
    op.create_index(
        "uq_meetings_series_occurrence",
        "meetings",
        ["series_id", "occurrence_at"],
        unique=True,
        postgresql_where=sa.text("series_id IS NOT NULL"),
    )
    op.create_index("ix_meetings_project_starts_at", "meetings", ["project_id", "starts_at"])
    for column in _MEETING_OPTIONAL_FKS:
        op.create_index(
            f"ix_meetings_{column}", "meetings", [column], postgresql_where=sa.text(f"{column} IS NOT NULL")
        )


def _create_people() -> None:
    op.create_table(
        "external_participants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("email", sa.String(320), nullable=True),
        sa.Column("organisation", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.CheckConstraint("length(btrim(name)) > 0", name="ck_external_participants_name"),
    )
    op.create_index(
        "ix_external_participants_project_name",
        "external_participants",
        ["project_id", sa.text("lower(name)")],
    )
    _provenance_indexes("external_participants")

    op.create_table(
        "meeting_participants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "external_participant_id",
            sa.Integer(),
            sa.ForeignKey("external_participants.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("role", sa.String(12), nullable=False, server_default=sa.text("'attendee'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.CheckConstraint(
            "num_nonnulls(user_id, external_participant_id) = 1", name="ck_meeting_participants_one_person"
        ),
        sa.CheckConstraint(_in("role", ("organizer", "attendee")), name="ck_meeting_participants_role"),
    )
    op.create_index("ix_meeting_participants_meeting_id", "meeting_participants", ["meeting_id"])
    op.create_index(
        "uq_meeting_participants_meeting_user",
        "meeting_participants",
        ["meeting_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    op.create_index(
        "uq_meeting_participants_meeting_external",
        "meeting_participants",
        ["meeting_id", "external_participant_id"],
        unique=True,
        postgresql_where=sa.text("external_participant_id IS NOT NULL"),
    )
    op.create_index(
        "ix_meeting_participants_user_id",
        "meeting_participants",
        ["user_id"],
        postgresql_where=sa.text("user_id IS NOT NULL"),
    )
    op.create_index(
        "ix_meeting_participants_external_participant_id",
        "meeting_participants",
        ["external_participant_id"],
        postgresql_where=sa.text("external_participant_id IS NOT NULL"),
    )
    _provenance_indexes("meeting_participants")


def _create_links() -> None:
    op.create_table(
        "meeting_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "target_wiki_page_id", sa.Integer(), sa.ForeignKey("wiki_pages.id", ondelete="CASCADE"), nullable=True
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.CheckConstraint(
            "num_nonnulls(target_issue_id, target_wiki_page_id) = 1", name="ck_meeting_links_one_target"
        ),
    )
    op.create_index("ix_meeting_links_meeting_id", "meeting_links", ["meeting_id"])
    for column, name in (("target_issue_id", "issue"), ("target_wiki_page_id", "wiki_page")):
        op.create_index(
            f"uq_meeting_links_meeting_{name}",
            "meeting_links",
            ["meeting_id", column],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
        op.create_index(
            f"ix_meeting_links_{column}", "meeting_links", [column], postgresql_where=sa.text(f"{column} IS NOT NULL")
        )
    _provenance_indexes("meeting_links")


def _grant(permissions: tuple[str, ...], having: str) -> None:
    for permission in permissions:
        op.execute(
            sa.text(
                """
                UPDATE roles
                   SET permissions = permissions || jsonb_build_array(CAST(:permission AS text))
                 WHERE builtin = 0
                   AND permissions @> jsonb_build_array(CAST(:having AS text))
                   AND NOT (permissions @> jsonb_build_array(CAST(:permission AS text)))
                   AND NOT (permissions @> '["*"]'::jsonb)
                """
            ).bindparams(permission=permission, having=having)
        )


def upgrade() -> None:
    op.add_column("projects", sa.Column("meeting_sequence", sa.Integer(), nullable=False, server_default=sa.text("0")))
    _create_meetings()
    _create_people()
    _create_links()

    op.add_column(
        "notifications",
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), nullable=True),
    )
    op.create_check_constraint(
        "ck_notifications_one_subject", "notifications", "meeting_id IS NULL OR issue_id IS NULL"
    )
    op.create_index(
        "ix_notifications_meeting_id",
        "notifications",
        ["meeting_id"],
        postgresql_where=sa.text("meeting_id IS NOT NULL"),
    )

    op.execute(
        """
        INSERT INTO enabled_modules (project_id, name)
        SELECT p.id, 'meetings' FROM projects p
         WHERE NOT EXISTS (
               SELECT 1 FROM enabled_modules m WHERE m.project_id = p.id AND m.name = 'meetings'
         )
        """
    )
    _grant(("view_meetings",), "view_issues")
    _grant(("view_meetings", "manage_meetings"), "manage_wiki")


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'meeting' OR meeting_id IS NOT NULL")
    op.drop_index("ix_notifications_meeting_id", table_name="notifications")
    op.drop_constraint("ck_notifications_one_subject", "notifications", type_="check")
    op.drop_column("notifications", "meeting_id")

    op.drop_table("meeting_links")
    op.drop_table("meeting_participants")
    op.drop_table("external_participants")
    op.drop_table("meetings")
    op.drop_column("projects", "meeting_sequence")

    op.execute("DELETE FROM enabled_modules WHERE name = 'meetings'")
    for permission in _PERMISSIONS:
        op.execute(
            sa.text("UPDATE roles SET permissions = permissions - CAST(:permission AS text)").bindparams(
                permission=permission
            )
        )
