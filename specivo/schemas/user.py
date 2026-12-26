"""User-related Pydantic schemas.

Three schema families:
- UserCreate: admin creating a new user (includes password).
- UserOut: public user response (no password_hash, no sensitive internals).
- UserProfile: current user's own profile (includes email, preferences).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field

from specivo.core.email_address import stored_email


def _stored_form(value: str) -> str:
    stored = stored_email(value)
    if stored is None:
        raise ValueError("value is not a valid email address: the domain cannot be written in IDNA form")
    return stored


#: An address as an account stores it: checked like ``EmailStr``, the domain in
#: lower-case A-labels (see :func:`specivo.core.email_address.stored_email`).
StoredEmailStr = Annotated[EmailStr, AfterValidator(_stored_form)]

# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class UserCreate(BaseModel):
    """Schema for admin-created users (POST /api/v1/admin/users).

    Password is optional — service accounts have no password.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    login: str = Field(
        min_length=3,
        max_length=100,
        pattern=r"^[a-z0-9_-]+$",
        description="Username: lowercase alphanumeric, underscore, hyphen only.",
    )
    email: StoredEmailStr = Field(description="User email address; stored with its domain in IDNA A-labels.")
    password: str | None = Field(
        default=None,
        max_length=128,
        description="Plain-text password. Omit for service accounts.",
    )
    display_name: str = Field(
        min_length=1,
        max_length=255,
        description="Full name or display name.",
    )
    # Optional profile fields
    firstname: str | None = Field(default=None, max_length=255)
    lastname: str | None = Field(default=None, max_length=255)
    language: str = Field(default="en", min_length=2, max_length=10)
    timezone: str = Field(default="UTC", max_length=50)
    # Admin flags
    is_admin: bool = False
    is_service_account: bool = False
    status: Literal["active", "pending_verification"] = "active"
    must_change_password: bool | None = Field(
        default=None,
        description=(
            "Require the account to replace this password at first sign-in. "
            "Left unset it defaults to true for a person given a password, and "
            "to false otherwise — a service account has no password to change, "
            "and setting it on one is rejected."
        ),
    )


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class UserOut(BaseModel):
    """Public user response — safe to expose to any authenticated user.

    Excludes: password_hash, failed_login_count, locked_until, preferences,
    email (private).
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    login: str
    display_name: str
    avatar_url: str | None
    is_service_account: bool
    #: The person a service account works for (its AI usage is billed as them).
    works_for_id: int | None = None
    created_at: datetime

    # Admin-visible fields included here for simplicity.
    # Endpoints should use UserProfile for /my/profile and
    # UserOut for /users/{id} (public view).
    is_admin: bool
    status: str
    language: str
    timezone: str
    last_login_at: datetime | None
    updated_at: datetime


class UserProfile(BaseModel):
    """Current user's own profile (GET /api/v1/my/profile).

    Includes private fields (email, preferences, verification timestamps)
    that should not be exposed in public user listings.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    login: str
    email: str
    display_name: str
    avatar_url: str | None
    language: str
    timezone: str
    status: str
    is_admin: bool
    is_service_account: bool
    email_verified_at: datetime | None
    last_login_at: datetime | None
    password_changed_at: datetime | None
    preferences: dict
    created_at: datetime
    updated_at: datetime


class UserDeactivatedOut(UserOut):
    """The account after ``POST /admin/users/{id}/deactivate/``, with what was revoked."""

    sessions_revoked: int
    api_keys_deactivated: int
    calendar_feeds_revoked: int = 0


class UserReactivatedOut(UserOut):
    """The account after ``POST /admin/users/{id}/reactivate/``.

    ``inactive_api_keys``: the account's keys that stay switched off. A
    reactivation never turns keys back on; the owner or an admin does that.
    """

    inactive_api_keys: int


class SignedOutEverywhereOut(BaseModel):
    """What ``POST /admin/users/{id}/sign-out-everywhere/`` ended."""

    sessions_revoked: int = Field(description="Refresh-token rows deleted: every session of the person")
    calendar_feeds_revoked: int = Field(description="Active calendar feeds of the person that were revoked")
