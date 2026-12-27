"""Role model for RBAC permission system."""

from enum import IntEnum

from sqlalchemy import Boolean, CheckConstraint, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, LockVersionMixin, TimestampMixin


class RoleBuiltin(IntEnum):
    """Values of ``roles.builtin`` (``ck_roles_builtin``)."""

    # An ordinary role, assigned to project memberships.
    CUSTOM = 0
    # The seeded Non member role: what a signed-in user holds on a public
    # project without a membership. Exactly one row.
    NON_MEMBER = 1
    # Reserved by the CHECK constraint and never created: an anonymous
    # visitor holds a transient role built from the project's
    # ``anonymous_permissions`` instead.
    ANONYMOUS = 2


# ``roles.system_key`` values (``ck_roles_system_key``): a stable marker for a
# custom role some feature relies on, so renaming the role never breaks it.
# The Automation role ``$git`` holds for merge automation.
ROLE_SYSTEM_KEY_AUTOMATION = "automation"
# The Issue mirror role ``$git`` holds while a repository mirrors its issues
# into the project. It is never given to people (``ProjectService``).
ROLE_SYSTEM_KEY_ISSUE_MIRROR = "issue_mirror"
# The Conversation bot role for the service account of a chat bot: it sends
# messages (``ingest_conversations``) and reads nothing.
ROLE_SYSTEM_KEY_CONVERSATION_BOT = "conversation_bot"
ROLE_SYSTEM_KEY_VALUES: tuple[str, ...] = (
    ROLE_SYSTEM_KEY_AUTOMATION,
    ROLE_SYSTEM_KEY_ISSUE_MIRROR,
    ROLE_SYSTEM_KEY_CONVERSATION_BOT,
)

# Name the Non member role is seeded with. Administrators may not rename it
# through the application, but code finds it by ``builtin``, never by name.
NON_MEMBER_ROLE_NAME = "Non member"

# ``roles.users_visibility`` values (``ck_roles_users_visibility``), Redmine's
# own spelling so imported values carry over unchanged.
USERS_VISIBILITY_ALL = "all"
USERS_VISIBILITY_MEMBERS = "members_of_visible_projects"
USERS_VISIBILITY_VALUES: tuple[str, ...] = (USERS_VISIBILITY_ALL, USERS_VISIBILITY_MEMBERS)

# ``roles.time_entries_visibility`` values (``ck_roles_time_entries_visibility``).
TIME_ENTRIES_VISIBILITY_ALL = "all"
TIME_ENTRIES_VISIBILITY_OWN = "own"
TIME_ENTRIES_VISIBILITY_VALUES: tuple[str, ...] = (TIME_ENTRIES_VISIBILITY_ALL, TIME_ENTRIES_VISIBILITY_OWN)

# ``roles.ai_usage_visibility`` values (``ck_roles_ai_usage_visibility``). The
# default is ``own``: per-person AI spend is shown to a role only when an
# administrator widens it (the seeded Manager role is ``all``).
AI_USAGE_VISIBILITY_ALL = "all"
AI_USAGE_VISIBILITY_OWN = "own"
AI_USAGE_VISIBILITY_VALUES: tuple[str, ...] = (AI_USAGE_VISIBILITY_ALL, AI_USAGE_VISIBILITY_OWN)


class Role(Base, TimestampMixin, LockVersionMixin):
    """Project role with a set of permissions.

    Roles are assigned to project members via the MemberRole join table.

    ``builtin`` holds a ``RoleBuiltin`` value. Builtin roles (``builtin > 0``)
    are system-managed, and the database enforces it:
    ``uq_roles_single_builtin`` allows one row per kind,
    ``ck_roles_builtin_not_assignable`` keeps them unassignable, the
    ``trg_protect_builtin_roles`` trigger refuses deleting them or changing any
    role's ``builtin``, and ``trg_reject_builtin_role_membership`` keeps them
    out of ``member_roles``. Their permissions remain editable.

    ``permissions``: list of permission string constants, e.g.
    ``["add_issues", "edit_issues"]``. Use ``["*"]`` to grant all permissions
    (Manager role).

    ``issues_visibility``:
    - ``"default"`` - non-private issues, plus the user's own private ones
    - ``"all"``     - currently the same as ``"default"``
    - with ``"all"`` or ``"default"``, a role that also grants ``view_private_issues``
      shows its members other people's private issues too (``issue_visibility_level``)
    - ``"own"``     - only the user's own issues: assigned to them, created for them by an agent
      (``Issue.on_behalf_of_id``), or authored by them; an agent's authorship counts only for
      the person it works for now (``specivo.services.issue_ownership``)

    ``users_visibility``:
    - ``"all"``                         - every active user
    - ``"members_of_visible_projects"`` - the user themselves and the members
      of projects the user can reach

    ``time_entries_visibility``:
    - ``"all"`` - every time entry in the project
    - ``"own"`` - only the entries the user logged

    ``ai_usage_visibility``:
    - ``"all"`` - every AI usage entry in the project
    - ``"own"`` - only the entries logged in the user's name (or reported by them)

    ``system_key`` marks a custom role a feature finds by key rather than by
    name (``ROLE_SYSTEM_KEY_VALUES``); such a role can be renamed but not
    deleted, and the key is never copied to another role.

    ``lock_version`` guards concurrent edits in the role editor. Reordering
    roles writes ``position`` with Core ``UPDATE`` statements and so does not
    bump it.

    ``users_visibility`` and ``time_entries_visibility`` default to ``"all"``,
    ``ai_usage_visibility`` to ``"own"``. When a user holds several roles the
    most permissive value wins; see ``permission_service``.
    """

    __tablename__ = "roles"

    __table_args__ = (
        CheckConstraint(
            "builtin IN (0, 1, 2)",
            name="ck_roles_builtin",
        ),
        CheckConstraint(
            "issues_visibility IN ('default', 'all', 'own')",
            name="ck_roles_issues_visibility",
        ),
        CheckConstraint(
            "users_visibility IN ('all', 'members_of_visible_projects')",
            name="ck_roles_users_visibility",
        ),
        CheckConstraint(
            "time_entries_visibility IN ('all', 'own')",
            name="ck_roles_time_entries_visibility",
        ),
        CheckConstraint(
            "ai_usage_visibility IN ('all', 'own')",
            name="ck_roles_ai_usage_visibility",
        ),
        CheckConstraint(
            "builtin = 0 OR NOT assignable",
            name="ck_roles_builtin_not_assignable",
        ),
        CheckConstraint(
            "system_key IS NULL OR system_key IN ('automation', 'issue_mirror', 'conversation_bot')",
            name="ck_roles_system_key",
        ),
        CheckConstraint(
            "system_key IS NULL OR builtin = 0",
            name="ck_roles_system_key_custom",
        ),
        Index(
            "uq_roles_system_key",
            "system_key",
            unique=True,
            postgresql_where=text("system_key IS NOT NULL"),
        ),
        Index(
            "uq_roles_single_builtin",
            "builtin",
            unique=True,
            postgresql_where=text("builtin > 0"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # Unique human-readable name (e.g. "Manager", "Developer")
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)

    # Display ordering in role lists; lower = first
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    # Whether this role can be assigned to project members via the UI
    assignable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    # A RoleBuiltin value; immutable once the row exists
    builtin: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # Stable marker for a role a feature relies on (ROLE_SYSTEM_KEY_VALUES), or None
    system_key: Mapped[str | None] = mapped_column(String(30), nullable=True)

    # List of permission strings granted by this role.  ["*"] = all permissions.
    permissions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")

    # Issue visibility scope for this role
    issues_visibility: Mapped[str] = mapped_column(
        String(30), nullable=False, default="default", server_default="default"
    )

    # Which users this role may list: every user, or members of reachable projects
    users_visibility: Mapped[str] = mapped_column(
        String(30), nullable=False, default=USERS_VISIBILITY_ALL, server_default=USERS_VISIBILITY_ALL
    )

    # Which time entries this role may read in a project: all, or the user's own
    time_entries_visibility: Mapped[str] = mapped_column(
        String(30), nullable=False, default=TIME_ENTRIES_VISIBILITY_ALL, server_default=TIME_ENTRIES_VISIBILITY_ALL
    )

    # Which AI usage entries this role may read in a project: all, or the user's own
    ai_usage_visibility: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AI_USAGE_VISIBILITY_OWN, server_default=AI_USAGE_VISIBILITY_OWN
    )

    # Extensible settings JSONB (reserved for future use, e.g. workflow options)
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    def __repr__(self) -> str:
        return f"<Role id={self.id} name={self.name!r} builtin={self.builtin}>"
