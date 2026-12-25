"""User model for authentication and account management."""

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin


class User(Base, TimestampMixin):
    """Platform user account.

    Covers human users and service accounts (agents). External SSO identities
    live in ``user_identities`` (``specivo.models.sso.UserIdentity``).
    Password hashing is handled by app/services/auth_utils.py (bcrypt).

    Indexes:
    - uq_users_login_ci: case-insensitive unique on LOWER(login)
    - uq_users_email_ci: case-insensitive unique on LOWER(email)
    - ix_users_status: for admin user listing
    - uq_users_single_anonymous: partial unique, at most one anonymous row
    """

    __tablename__ = "users"

    __table_args__ = (
        # Case-insensitive unique indexes — plain unique=True on the column is
        # NOT used. These expression-based indexes enforce uniqueness and prevent
        # concurrent inserts of "Alice" and "alice".
        # text() columns are used so autogenerate emits the correct DDL:
        #   CREATE UNIQUE INDEX uq_users_login_ci ON users (LOWER(login))
        Index("uq_users_login_ci", func.lower(text("login")), unique=True),
        Index("uq_users_email_ci", func.lower(text("email")), unique=True),
        # Index for admin user listing filtered by status
        Index("ix_users_status", "status"),
        # Status must be one of the defined account states
        CheckConstraint(
            "status IN ('active', 'locked', 'pending_verification', 'deactivated')",
            name="ck_users_status",
        ),
        # A service account has no password: it cannot log in with one and the
        # change-password endpoint refuses it. A forced-change flag on such a
        # row would lock an agent out of the instance with no visible cause,
        # so the rule is enforced by the database rather than by every code
        # path that remembers it.
        CheckConstraint(
            "NOT (must_change_password AND is_service_account)",
            name="ck_users_no_forced_change_for_service_account",
        ),
        # The anonymous user (``specivo.services.anonymous_user_service``) is a
        # single reserved row that must never be able to act: at most one such
        # row, and never active, an administrator, a service account or the
        # holder of a password. The ``reject_anonymous_principal`` trigger,
        # which has no ORM counterpart, keeps it out of memberships and groups.
        Index(
            "uq_users_single_anonymous",
            "is_anonymous",
            unique=True,
            postgresql_where=text("is_anonymous"),
        ),
        CheckConstraint(
            "NOT is_anonymous OR (status = 'deactivated' AND NOT is_admin AND NOT is_service_account"
            " AND password_hash IS NULL AND NOT must_change_password)",
            name="ck_users_anonymous_inert",
        ),
        # Logins starting with ``$`` are system principals (``$anonymous``,
        # ``$git``): they never hold a password or administrator rights, so
        # nobody can sign in as one or act through one beyond what it is given.
        CheckConstraint(
            "login NOT LIKE '$%' OR (password_hash IS NULL AND NOT is_admin)",
            name="ck_users_system_principal_inert",
        ),
        # Only a service account (an agent) works for somebody, and never for itself.
        CheckConstraint(
            "works_for_id IS NULL OR (is_service_account AND works_for_id <> id)",
            name="ck_users_works_for_agent",
        ),
        Index("ix_users_works_for_id", "works_for_id", postgresql_where=text("works_for_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    # --- Identity ---
    login: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    mail_reply_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # A native bcrypt hash (``$2b$...``), or ``<algorithm>$...`` for a hash
    # imported from another system and verified by that legacy hasher until the
    # first sign-in replaces it — see ``specivo.services.password_hashers``.
    # NULL for accounts without a password (service accounts, anonymous).
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # --- Display ---
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # avatar_url: populated from Gravatar or uploaded file
    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # --- Localisation ---
    language: Mapped[str] = mapped_column(String(10), nullable=False, default="en", server_default="en")
    timezone: Mapped[str] = mapped_column(String(50), nullable=False, default="UTC", server_default="UTC")

    # --- Account state ---
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default="active")
    # Why the account is deactivated (``UserService.deactivate``'s ``reason``:
    # ``admin``, ``scim_deprovision`` ...); cleared on reactivation. SCIM only
    # reactivates an account SCIM deactivated.
    deactivation_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_service_account: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # The person a service account (an agent) works for: the AI usage the agent
    # reports is billed through that person's billing accounts and plans
    # (``specivo.services.ai_billing_resolution``), and the agent acts on that
    # person's behalf (``specivo.services.acting_principal``). Set by
    # administrators. No ``ON DELETE`` action (``NO ACTION``): the person cannot be deleted
    # while an agent works for them, so an agent never turns autonomous by
    # accident; an administrator reassigns it or clears this first.
    works_for_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    # Set when somebody other than the account owner chose the current password
    # (an administrator, an import). The owner is refused everything except the
    # way out until they replace it — see ``specivo.core.security`` for the API
    # side and ``specivo.web.deps.get_current_user_optional`` for the web side.
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Marks the one reserved row that stands for a visitor without an account.
    # Created by migration; see ``__table_args__`` for what keeps it inert.
    is_anonymous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # --- Brute-force protection ---
    failed_login_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- Verification / lifecycle timestamps ---
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- User preferences (global defaults, per-project prefs on members table) ---
    preferences: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    @property
    def is_system_principal(self) -> bool:
        """The anonymous user or another reserved ``$`` login such as ``$git``: never signs in."""
        return self.is_anonymous or self.login.startswith("$")

    def __repr__(self) -> str:
        return f"<User id={self.id} login={self.login!r} status={self.status!r}>"
