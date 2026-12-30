"""Project, EnabledModule, ProjectKeyAlias, ProjectKeyRefreshRequest models for the Specivo tracker."""

from datetime import datetime

from sqlalchemy import (
    CHAR,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.core.utils import utcnow
from specivo.models.base import Base, TimestampMixin

# ``projects.status`` of a project in use (ck_projects_status). Anonymous
# access applies only to active projects.
PROJECT_STATUS_ACTIVE = 1


class Project(Base, TimestampMixin):
    """Tracker project.

    ``status`` values:
    - 1: active
    - 5: closed
    - 9: archived

    ``path``: ltree label path, e.g. ``"specivo.tracker"``.  Stored as Text;
    a GiST index with ltree_ops is added in ``__table_args__`` so PostgreSQL
    can use ltree operators for ancestor/descendant queries.

    ``key``: uppercase project key (e.g. ``SPV``).  Used as issue prefix:
    ``SPV-42``.  Constrained to ``^[A-Z][A-Z0-9]{1,127}$`` via CHECK.

    ``issue_sequence``: monotonically-increasing counter for issue numbers
    within this project.  Updated atomically via UPDATE … RETURNING.
    """

    __tablename__ = "projects"

    __table_args__ = (
        # GiST index using ltree_ops so PostgreSQL can use ltree operators
        Index("ix_projects_path_gist", "path", postgresql_using="gist"),
        Index("ix_projects_parent_id", "parent_id"),
        Index("ix_projects_deleting_at", "deleting_at", postgresql_where=text("deleting_at IS NOT NULL")),
        Index("ix_projects_reporting_currency_code", "reporting_currency_code"),
        CheckConstraint(
            "key ~ '^[A-Z][A-Z0-9]{1,127}$'",
            name="ck_projects_key_format",
        ),
        CheckConstraint(
            "status IN (1, 5, 9)",
            name="ck_projects_status",
        ),
        # The only permissions an anonymous visitor can ever hold. The
        # jsonb_typeof guard matters: ``<@`` also accepts a bare string.
        CheckConstraint(
            "jsonb_typeof(anonymous_permissions) = 'array' "
            'AND anonymous_permissions <@ \'["view_issues", "view_wiki"]\'::jsonb',
            name="ck_projects_anonymous_permissions_allowed",
        ),
        # A project that is not public cannot be opened to anonymous visitors.
        CheckConstraint(
            "is_public OR anonymous_permissions = '[]'::jsonb",
            name="ck_projects_anonymous_permissions_public",
        ),
        # Partial index over the few projects opted in to anonymous reading.
        Index(
            "ix_projects_anonymous_readable",
            "id",
            postgresql_where=text("anonymous_permissions <> '[]'::jsonb"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # URL slug — lowercase, kebab-case, globally unique
    identifier: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)

    # Uppercase project key used as issue prefix (SPV, ACME, …)
    key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)

    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=True,
    )

    # ltree path stored as text; DB column is ltree type (set in migration)
    path: Mapped[str] = mapped_column(Text, nullable=False)

    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    inherit_members: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # What a visitor without an account may read here: a subset of
    # ["view_issues", "view_wiki"], and empty unless ``is_public``. Written only
    # through ``specivo.services.anonymous_access_service`` (instance admins,
    # audited). Deliberately absent from the member-facing project schemas.
    anonymous_permissions: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    # 1=active, 5=closed, 9=archived
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    # The key remains reserved while the hidden project is being purged.
    deleting_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purge_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purge_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    purge_last_error: Mapped[str | None] = mapped_column(Text)
    purge_progress: Mapped[dict[str, int] | None] = mapped_column(JSONB)

    # Atomic counter for PROJECT-NNN issue numbers
    issue_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # Atomic counter for meeting numbers (meeting:PROJECT/N); numbers are never reused.
    meeting_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # Atomic counter for decision numbers (decision:PROJECT/N); numbers are never reused.
    decision_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # Hex color for project card border (e.g. "#c49a3c")
    color: Mapped[str | None] = mapped_column(String(7), nullable=True)

    # Optional per-project full-text-search analyzer language (a Postgres
    # regconfig name like "russian"). NULL = inherit the instance-wide default.
    fts_language: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Currency this project's money reports are shown in. NULL = the instance
    # setting ``reporting_currency`` (see ``CurrencyService.reporting_currency_for``).
    reporting_currency_code: Mapped[str | None] = mapped_column(
        CHAR(3),
        ForeignKey("currencies.code", ondelete="RESTRICT"),
        nullable=True,
    )

    # Extensible JSONB settings bag
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    # When the last full link graph rebuild of this project finished. Set on
    # creation (a new project has nothing to index) and by every full rebuild;
    # NULL (an upgraded instance, a restored dump) makes the periodic backfill
    # task queue a rebuild. No server default, so the migration leaves
    # existing rows NULL.
    links_rebuilt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=utcnow)

    # Pending text-link refresh after a key change (set by the backfill task
    # from ``project_key_refresh_requests``) and the failed rebuilds since.
    # Internal to the backfill worker.
    links_key_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    links_key_refresh_attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=text("0")
    )

    def __repr__(self) -> str:
        return f"<Project id={self.id} key={self.key!r} identifier={self.identifier!r}>"


class EnabledModule(Base):
    """Records which modules are active for a given project.

    Module names: ``"issue_tracking"``, ``"wiki"``, ``"time_tracking"``, ``"meetings"``,
    ``"conversations"``.
    """

    __tablename__ = "enabled_modules"

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_enabled_modules_project_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    name: Mapped[str] = mapped_column(String(64), nullable=False)

    def __repr__(self) -> str:
        return f"<EnabledModule project_id={self.project_id} name={self.name!r}>"


class ProjectKeyAlias(Base):
    """Historical project key alias for redirect after rename.

    When a project key is changed (e.g. ACME → NEWCO), the old key
    is stored here so that API lookups using the retired key can
    resolve to the current project.
    """

    __tablename__ = "project_key_aliases"

    __table_args__ = (
        Index("ix_project_key_aliases_project_id", "project_id"),
        Index("ix_project_key_aliases_renamed_by_id", "renamed_by_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    old_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)

    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    renamed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    renamed_by_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<ProjectKeyAlias old_key={self.old_key!r} project_id={self.project_id}>"


class ProjectKeyRefreshRequest(Base):
    """A project key that appeared, changed or went away, waiting for the link graph backfill.

    Written in the transaction of the key change; the backfill task looks for
    saved text that mentions the key, marks those projects for a rebuild and
    deletes the row. No foreign key: the project may be gone.
    """

    __tablename__ = "project_key_refresh_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __repr__(self) -> str:
        return f"<ProjectKeyRefreshRequest key={self.key!r} project_id={self.project_id}>"
