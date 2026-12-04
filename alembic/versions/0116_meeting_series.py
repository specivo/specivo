"""Meeting series: recurring meetings on the shared recurrence engine, standing topics, speaker memory.

Create Date: 2026-12-04
Revision ID: 0116
Revises: 0115

Creates ``meeting_series`` (the rule in ``recurrence`` JSONB plus ``dtstart``
and ``timezone``), ``meeting_series_participants``, ``meeting_series_topics``
and ``meeting_series_speakers``, and turns ``meetings.series_id`` (a plain
column since the meetings revision) into a foreign key to the series
(``ON DELETE SET NULL``: a deleted series leaves its meetings). Existing
meetings keep ``series_id`` NULL; nothing needs to be run after the upgrade.

Core tables only (no ``conv`` table is touched).

Downgrade: sets every ``meetings.series_id`` and ``occurrence_at`` to NULL,
drops the foreign key and the four tables. The meetings themselves stay.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0116"
down_revision = "0115"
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
_ONE_PERSON = "num_nonnulls(user_id, external_participant_id) = 1"
_FK_NAME = "fk_meetings_series_id_meeting_series"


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


def _person_columns() -> list[sa.Column]:
    return [
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "external_participant_id",
            sa.Integer(),
            sa.ForeignKey("external_participants.id", ondelete="CASCADE"),
            nullable=True,
        ),
    ]


def _person_indexes(table: str) -> None:
    for column in ("user_id", "external_participant_id"):
        op.create_index(f"ix_{table}_{column}", table, [column], postgresql_where=sa.text(f"{column} IS NOT NULL"))


def _series_fk() -> sa.Column:
    return sa.Column(
        "series_id", sa.Integer(), sa.ForeignKey("meeting_series.id", ondelete="CASCADE"), nullable=False
    )


def _create_series() -> None:
    op.create_table(
        "meeting_series",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("location", sa.String(500), nullable=True),
        sa.Column("dtstart", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("recurrence", JSONB(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("visibility", sa.String(12), nullable=False, server_default=sa.text("'project'")),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("lock_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(_in("visibility", ("project", "participants")), name="ck_meeting_series_visibility"),
        sa.CheckConstraint("duration_minutes BETWEEN 1 AND 1440", name="ck_meeting_series_duration"),
        sa.CheckConstraint("length(btrim(name)) > 0", name="ck_meeting_series_name"),
    )
    op.create_index("ix_meeting_series_project_id", "meeting_series", ["project_id"])
    op.create_index(
        "ix_meeting_series_author_id", "meeting_series", ["author_id"], postgresql_where=sa.text("author_id IS NOT NULL")
    )


def _create_participants() -> None:
    table = "meeting_series_participants"
    op.create_table(
        table,
        sa.Column("id", sa.Integer(), primary_key=True),
        _series_fk(),
        *_person_columns(),
        sa.Column("role", sa.String(12), nullable=False, server_default=sa.text("'attendee'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.CheckConstraint(_ONE_PERSON, name=f"ck_{table}_one_person"),
        sa.CheckConstraint(_in("role", ("organizer", "attendee")), name=f"ck_{table}_role"),
    )
    op.create_index(f"ix_{table}_series_id", table, ["series_id"])
    for column, name in (("user_id", "user"), ("external_participant_id", "external")):
        op.create_index(
            f"uq_{table}_series_{name}",
            table,
            ["series_id", column],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    _person_indexes(table)
    _provenance_indexes(table)


def _create_topics() -> None:
    table = "meeting_series_topics"
    op.create_table(
        table,
        sa.Column("id", sa.Integer(), primary_key=True),
        _series_fk(),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.UniqueConstraint("series_id", "issue_id", name="uq_meeting_series_topics_series_issue"),
    )
    op.create_index(f"ix_{table}_issue_id", table, ["issue_id"])
    _provenance_indexes(table)


def _create_speakers() -> None:
    table = "meeting_series_speakers"
    op.create_table(
        table,
        sa.Column("id", sa.Integer(), primary_key=True),
        _series_fk(),
        sa.Column("label_normalized", sa.String(200), nullable=False),
        *_person_columns(),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        *_provenance_columns(),
        sa.UniqueConstraint("series_id", "label_normalized", name="uq_meeting_series_speakers_series_label"),
        sa.CheckConstraint(_ONE_PERSON, name=f"ck_{table}_one_person"),
    )
    _person_indexes(table)
    _provenance_indexes(table)


def upgrade() -> None:
    _create_series()
    _create_participants()
    _create_topics()
    _create_speakers()
    op.create_foreign_key(_FK_NAME, "meetings", "meeting_series", ["series_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint(_FK_NAME, "meetings", type_="foreignkey")
    op.execute("UPDATE meetings SET series_id = NULL, occurrence_at = NULL WHERE series_id IS NOT NULL")
    op.drop_table("meeting_series_speakers")
    op.drop_table("meeting_series_topics")
    op.drop_table("meeting_series_participants")
    op.drop_table("meeting_series")
