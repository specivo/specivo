"""Admin users API — list, create, change email, reset password, lock/unlock, deactivate/reactivate, revoke feeds,
sign out everywhere."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api, require_admin_session_api
from specivo.api.v1.hermes_receivers import created_out, patched_out
from specivo.core.access_tokens import request_session_id
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, ConflictError, NotFoundError
from specivo.core.utils import utcnow
from specivo.models.user import User
from specivo.realtime.control import user_disabled
from specivo.schemas.auth import ApiKeyCreate, ApiKeyCreated, ApiKeyOut
from specivo.schemas.calendar_feed import CalendarFeedsRevoked
from specivo.schemas.hermes import (
    HermesReceiverCreate,
    HermesReceiverCreated,
    HermesReceiverOut,
    HermesReceiverPatched,
    HermesReceiverUpdate,
)
from specivo.schemas.sso import UserIdentityOut
from specivo.schemas.user import (
    SignedOutEverywhereOut,
    UserCreate,
    UserDeactivatedOut,
    UserOut,
    UserReactivatedOut,
)
from specivo.services.anonymous_user_service import real_users_clause, refuse_system_user
from specivo.services.api_key_scope import project_keys_by_api_key
from specivo.services.api_key_service import ApiKeyService
from specivo.services.audit_best_effort import best_effort_audit
from specivo.services.auth_utils import hash_password
from specivo.services.browser_session import require_browser_session
from specivo.services.calendar_feed_revocation import admin_revoke_feeds
from specivo.services.email_change_service import EmailChangeService
from specivo.services.hermes_receiver_service import HermesReceiverService
from specivo.services.mail_reply_revocation import revoke_mail_reply_addresses
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.sso.identity_service import IdentityService
from specivo.services.user_service import UserService

router = APIRouter(tags=["admin-users"])
_audit = SecurityAuditService()


async def _audit_member_change(
    db: AsyncSession, request: Request, admin: User, action: str, target: User, **extra: int | str
) -> None:
    """Audit an administrator's change to an account; a failed write is logged and never undoes the change."""
    async with best_effort_audit(db, action, user_id=admin.id, target_user_id=target.id):
        await _audit.log_event(
            session=db,
            event_type=AuditEvent.MEMBER_CHANGE,
            user_id=admin.id,
            details={"action": action, "target_user_id": target.id, "target_login": target.login, **extra},
            request=request,
        )


class ResetPasswordRequest(BaseModel):
    password: str = Field(max_length=128)
    must_change_password: bool | None = Field(
        default=None,
        description=(
            "Require the user to replace this password at first sign-in. "
            "Left unset it defaults to true for a person and false for a "
            "service account, which has no password to change."
        ),
    )


def _forced_change_for(
    requested: bool | None,
    *,
    is_service_account: bool,
    has_password: bool,
) -> bool:
    """Resolve the forced password-change flag for an admin-set password.

    An administrator who types somebody else's password knows it, so the safe
    default is to make them replace it — that is what ``requested is None``
    resolves to for a person with a password.

    A service account is refused outright rather than quietly ignored. It
    authenticates with an API key, cannot log in with a password and cannot use
    the change-password endpoint, so the flag would strand it; the database
    CHECK says the same thing, and this turns it into an answer the caller can
    read instead of an integrity error.
    """
    if requested and is_service_account:
        raise AppError(
            code="validation_error",
            message=(
                "A service account cannot be required to change its password. "
                "Service accounts authenticate with an API key and have no password to change."
            ),
            status_code=422,
            field="must_change_password",
        )
    if requested is not None:
        return requested
    return has_password and not is_service_account


@router.get("/admin/users/", response_model=list[UserOut])
async def list_users(
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
    q: str = Query("", max_length=100),
    status: str = Query("", max_length=20),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
) -> list[UserOut]:
    """List all users (admin only). Optional search by login/display_name."""
    stmt = select(User).where(real_users_clause())
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(or_(User.login.ilike(pattern), User.display_name.ilike(pattern)))
    if status:
        stmt = stmt.where(User.status == status)
    stmt = stmt.order_by(User.id).offset(offset).limit(limit)
    result = await db.execute(stmt)
    return [UserOut.model_validate(u) for u in result.scalars().all()]


@router.post("/admin/users/", response_model=UserOut, status_code=201)
async def create_user(
    data: UserCreate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> UserOut:
    """Create a new user (admin only).

    An API key may create service accounts only (no password, refused by
    password sign-in), which is how automation provisions agents. A person,
    an administrator or any account with a password needs a signed-in
    session: a person created with an email the key holder controls could
    be taken over through forgot-password.
    """
    from specivo.core.config import get_settings

    if data.password or data.is_admin or not data.is_service_account:
        require_browser_session(admin.id)

    settings = get_settings()
    if data.password and len(data.password) < settings.password_min_length:
        raise AppError(
            code="validation_error",
            message=f"Password must be at least {settings.password_min_length} characters",
            status_code=422,
            field="password",
        )

    existing = await db.execute(
        select(User).where(
            or_(
                func.lower(User.login) == data.login.lower(),
                func.lower(User.email) == data.email.lower(),
            )
        )
    )
    if existing.scalar_one_or_none():
        raise ConflictError(message="A user with this login or email already exists")

    now = utcnow()
    user = User(
        login=data.login,
        email=data.email,
        password_hash=hash_password(data.password) if data.password else None,
        display_name=data.display_name,
        language=data.language,
        timezone=data.timezone,
        status=data.status,
        is_admin=False,  # admin promotion only via CLI inside container
        is_service_account=data.is_service_account,
        email_verified_at=now if data.status == "active" else None,
        password_changed_at=now if data.password else None,
        must_change_password=_forced_change_for(
            data.must_change_password,
            is_service_account=data.is_service_account,
            has_password=bool(data.password),
        ),
    )
    db.add(user)
    await db.flush()
    await db.refresh(user)

    await _audit_member_change(db, request, admin, "user_created", user)

    await db.commit()  # commit before response to avoid reload race condition
    return UserOut.model_validate(user)


@router.post("/admin/users/{user_id}/reset-password/")
async def reset_password(
    user_id: int,
    body: ResetPasswordRequest,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Reset a user's password (admin only)."""
    from specivo.core.config import get_settings

    settings = get_settings()
    if len(body.password) < settings.password_min_length:
        raise AppError(
            code="validation_error",
            message=f"Password must be at least {settings.password_min_length} characters",
            status_code=422,
            field="password",
        )
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise NotFoundError(message="User not found")
    refuse_system_user(user)

    # Resolved before anything is written, so a refused combination leaves the
    # stored password exactly as it was.
    forced_change = _forced_change_for(
        body.must_change_password,
        is_service_account=user.is_service_account,
        has_password=True,
    )

    user.password_hash = hash_password(body.password)
    user.password_changed_at = utcnow()
    user.failed_login_count = 0
    user.locked_until = None
    user.must_change_password = forced_change
    # A reset is compromise recovery: every session of the account ends now,
    # access tokens included, and so do its calendar feed URLs.
    revoked = await _user_svc.revoke_sessions_and_feeds(db, user.id, reason="admin_password_reset", actor_id=admin.id)
    await db.flush()

    await _audit_member_change(
        db,
        request,
        admin,
        "password_reset",
        user,
        calendar_feeds_revoked=revoked.calendar_feeds_revoked,
        email_changes_cancelled=revoked.email_changes_cancelled,
        password_resets_cancelled=revoked.password_resets_cancelled,
    )

    return {"detail": "Password reset successfully"}


class AdminEmailChange(BaseModel):
    """Body of ``PATCH /admin/users/{id}/email/``."""

    email: str = Field(max_length=320)


@router.patch(
    "/admin/users/{user_id}/email/",
    response_model=UserOut,
    summary="Change a user's email address directly (admin only, signed-in session)",
    responses={
        400: {"description": "The address is the current one"},
        409: {"description": "Another account uses the address"},
        422: {"description": "Not a valid email address"},
    },
)
async def change_user_email(
    user_id: int,
    body: AdminEmailChange,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> UserOut:
    """Set the address and mark it verified, without a confirmation link.

    Session-only: the address receives password reset links, so setting it
    hands out a way to sign in. The person's sessions and calendar feeds end
    (an administrator changing their own address keeps the session they call
    with). The change is audited (``email_changed``, ``by: admin``) and both
    the old and the new address get a notice.
    """
    target = await _get_user_or_404(db, user_id)
    await EmailChangeService().admin_set_email(
        db, target, body.email, admin=admin, caller_session_id=await request_session_id(request, db, admin.id)
    )
    await db.commit()
    await db.refresh(target)
    return UserOut.model_validate(target)


class AgentWorksFor(BaseModel):
    """Body of ``PUT /admin/users/{id}/works-for/``."""

    works_for_id: int | None = Field(
        default=None, description="The person the service account works for; null for nobody."
    )


@router.put(
    "/admin/users/{user_id}/works-for/",
    response_model=UserOut,
    summary="Set the person a service account works for (admin signed in only)",
    responses={
        403: {"description": "Called with an API key or a login token (api_key_not_allowed)"},
        404: {"description": "No such user"},
        422: {
            "description": (
                "Not a service account, the owner is not an active person, "
                "or an administrator agent for a non-admin (works_for_admin_agent)"
            )
        },
    },
)
async def set_works_for(
    user_id: int,
    body: AgentWorksFor,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> UserOut:
    """The AI usage the agent reports is billed through that person's billing accounts and plans.

    Its entries are resolved again at once; the change is audited. Needs an
    administrator in a browser session: an API key, whoever it belongs to, or a login token gets 403
    ``api_key_not_allowed``. The person decides what an administrator agent
    may do (``acting_principal.admin_held_back``), so an agent that could
    clear its own link, or another agent's, would keep its admin rights after
    its person lost theirs.
    """
    from specivo.services.agent_owner_service import AgentOwnerService

    target = await _get_user_or_404(db, user_id)
    await AgentOwnerService().set_works_for(db, target, body.works_for_id, actor=admin, request=request)
    await db.commit()
    await db.refresh(target)
    return UserOut.model_validate(target)


# ---------------------------------------------------------------------------
# Lock / unlock
# ---------------------------------------------------------------------------


class LockUserRequest(BaseModel):
    """Optional body for the lock endpoint."""

    locked_until: datetime | None = Field(
        default=None,
        description="If provided, lock expires at this UTC datetime. Otherwise permanent.",
    )


@router.post("/admin/users/{user_id}/lock/", response_model=UserOut)
async def lock_user(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
    body: LockUserRequest | None = None,
) -> UserOut:
    """Lock a user account (admin only). Cannot lock yourself."""
    if user_id == admin.id:
        raise AppError(code="self_lock", message="Cannot lock your own account", status_code=400)

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise NotFoundError(message="User not found")
    refuse_system_user(user)

    user.status = "locked"
    user.locked_until = body.locked_until if body else None
    await db.flush()
    # A locked account signs in nowhere: close its live update sockets.
    user_disabled(db, user.id)
    await db.refresh(user)

    await _audit_member_change(db, request, admin, "user_locked", user)

    return UserOut.model_validate(user)


@router.post("/admin/users/{user_id}/unlock/", response_model=UserOut)
async def unlock_user(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> UserOut:
    """Unlock a user account (admin only). Cannot unlock yourself."""
    if user_id == admin.id:
        raise AppError(code="self_unlock", message="Cannot unlock your own account", status_code=400)

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise NotFoundError(message="User not found")
    refuse_system_user(user)

    user.status = "active"
    user.locked_until = None
    user.failed_login_count = 0
    await db.flush()
    await db.refresh(user)

    await _audit_member_change(db, request, admin, "user_unlocked", user)

    return UserOut.model_validate(user)


# ---------------------------------------------------------------------------
# Deactivate / reactivate (deprovisioning)  # noqa: ERA001
# ---------------------------------------------------------------------------

_user_svc = UserService()


@router.post(
    "/admin/users/{user_id}/deactivate/",
    response_model=UserDeactivatedOut,
    summary="Deactivate a user: revoke every session and calendar feed, switch off every API key (admin only)",
    responses={
        400: {"description": "Cannot deactivate your own account"},
        409: {"description": "The last active administrator cannot be deactivated"},
    },
)
async def deactivate_user(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> UserDeactivatedOut:
    """Deactivate the account, for every kind of user (password, SSO, service account).

    In one transaction: ``status`` becomes ``deactivated``, every session is
    revoked (its access tokens stop working on the next request), every API
    key is switched off (``is_active=false``; the keys are kept for the audit
    trail) and every calendar feed is revoked. Reactivating the account later
    does not switch the keys back on, nor bring the feeds back.
    """
    if user_id == admin.id:
        raise AppError(code="self_deactivate", message="Cannot deactivate your own account", status_code=400)
    user = await _get_user_or_404(db, user_id)
    # The service records the USER_DEPROVISIONED audit event (actor: this admin).
    result = await _user_svc.deactivate(db, user, reason="admin", actor_id=admin.id)
    await db.refresh(user)

    await db.commit()  # commit before response to avoid reload race condition
    return UserDeactivatedOut.model_validate(
        {
            **UserOut.model_validate(user).model_dump(),
            "sessions_revoked": result.sessions_revoked,
            "api_keys_deactivated": result.api_keys_deactivated,
            "calendar_feeds_revoked": result.calendar_feeds_revoked,
        }
    )


@router.post(
    "/admin/users/{user_id}/reactivate/",
    response_model=UserReactivatedOut,
    summary="Reactivate a deactivated user; its API keys stay inactive (admin only)",
)
async def reactivate_user(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> UserReactivatedOut:
    """Let a deactivated account sign in again.

    Its API keys are **not** switched back on: ``inactive_api_keys`` says how
    many stay off. The owner (or an admin) re-enables or replaces them.
    """
    user = await _get_user_or_404(db, user_id)
    inactive = await _user_svc.reactivate(db, user, actor_id=admin.id)
    await db.refresh(user)

    await _audit_member_change(db, request, admin, "user_reactivated", user)

    await db.commit()  # commit before response to avoid reload race condition
    return UserReactivatedOut.model_validate(
        {**UserOut.model_validate(user).model_dump(), "inactive_api_keys": inactive}
    )


@router.post(
    "/admin/users/{user_id}/calendar-feeds/revoke/",
    response_model=CalendarFeedsRevoked,
    summary="Revoke every calendar feed of a user (admin signed in only)",
    responses={
        403: {"description": "Not an administrator, or called with an API key or a login token (api_key_not_allowed)"},
        404: {"description": "No such user"},
    },
)
async def revoke_user_calendar_feeds(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> CalendarFeedsRevoked:
    """Revoke all of the person's calendar feeds at once: their URLs answer 404 from now on.

    For incident response, without deactivating the account. Needs an
    administrator in a browser session: an API key or a login token gets 403 ``api_key_not_allowed``.
    Audited as ``calendar_feeds_revoked`` with the count (no token), also when
    the person had none. Other people's feeds are untouched.
    """
    target = await _get_user_or_404(db, user_id)
    revoked = await admin_revoke_feeds(db, target, admin, request=request)
    await db.commit()
    return CalendarFeedsRevoked(revoked=revoked)


@router.post(
    "/admin/users/{user_id}/reply-addresses/revoke/",
    status_code=204,
    summary="Revoke every reply address of a user (admin signed in only)",
    responses={
        403: {"description": "Not an administrator, or called with an API key or a login token"},
        404: {"description": "No such user"},
    },
)
async def revoke_user_reply_addresses(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Every reply address in the person's earlier notifications stops working; new ones work.

    Audited as ``mail_reply_addresses_revoked``. Needs an administrator in a
    browser session.
    """
    target = await _get_user_or_404(db, user_id)
    await revoke_mail_reply_addresses(db, target, admin, request)
    await db.commit()
    return Response(status_code=204)


@router.post(
    "/admin/users/{user_id}/sign-out-everywhere/",
    response_model=SignedOutEverywhereOut,
    summary="End every session and calendar feed of a user (admin signed in only)",
    responses={
        400: {"description": "The administrator named themselves (sign_out_self): use /auth/logout-all/"},
        403: {"description": "Not an administrator, or called with an API key (api_key_not_allowed)"},
        404: {"description": "No such user"},
    },
)
async def sign_user_out_everywhere(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> SignedOutEverywhereOut:
    """End all of the person's sessions and revoke all of their calendar feeds, in one step.

    For a suspected account compromise. Every browser and app of the person is
    signed out from its next request on, and every feed URL answers 404. API
    keys, the password and the account status stay as they are. Needs an
    administrator signed in: an API key gets 403 ``api_key_not_allowed``.
    Audited as ``member_change`` (``signed_out_everywhere``) with both counts,
    never a token. To end only leaked feed URLs, use
    ``/admin/users/{id}/calendar-feeds/revoke/``.
    """
    target = await _get_user_or_404(db, user_id)
    done = await _user_svc.admin_sign_out_everywhere(db, target, admin, request=request)
    await db.commit()
    return SignedOutEverywhereOut(
        sessions_revoked=done.sessions_revoked, calendar_feeds_revoked=done.calendar_feeds_revoked
    )


# ---------------------------------------------------------------------------
# API keys for a specific user (admin manages another user's keys)
# ---------------------------------------------------------------------------

_api_key_svc = ApiKeyService()


@router.get(
    "/admin/users/{user_id}/api-keys/",
    response_model=list[ApiKeyOut],
    summary="List API keys for a user (admin only)",
)
async def list_user_api_keys(
    user_id: int,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> list[ApiKeyOut]:
    """Return all API keys for the specified user."""
    target = await _get_user_or_404(db, user_id)
    keys = await _api_key_svc.list_keys(session=db, user_id=target.id)
    project_keys = await project_keys_by_api_key(db, keys)
    return [ApiKeyOut.model_validate(k).model_copy(update={"project_keys": project_keys[k.id]}) for k in keys]


@router.post(
    "/admin/users/{user_id}/api-keys/",
    response_model=ApiKeyCreated,
    status_code=201,
    summary="Create API key for a user (admin only)",
    responses={201: {"description": "Key created - raw_key shown once"}},
)
async def create_user_api_key(
    user_id: int,
    body: ApiKeyCreate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> ApiKeyCreated:
    """Create an API key for the specified user. The raw key is returned ONCE.

    ``scopes`` optionally limits the key to some projects (``{"projects": [...]}``, by key
    or id). Each must exist; the user need not be a member yet, and the key never reaches
    more than the user's own roles allow.
    """
    target = await _get_user_or_404(db, user_id)
    key, raw_key = await _api_key_svc.create_key(
        session=db,
        user_id=target.id,
        name=body.name,
        scopes=body.scopes,
        expires_at=body.expires_at,
        ip_allowlist=body.ip_allowlist,
        check_scope_access=False,
    )

    await _audit_member_change(db, request, admin, "api_key_created", target, key_name=body.name)

    return ApiKeyCreated(
        id=key.id,
        name=key.name,
        key_prefix=key.key_prefix,
        raw_key=raw_key,
        scopes=key.scopes,
        project_keys=(await project_keys_by_api_key(db, [key]))[key.id],
        expires_at=key.expires_at,
        created_at=key.created_at,
    )


@router.delete(
    "/admin/users/{user_id}/api-keys/{key_id}/",
    status_code=204,
    summary="Revoke (delete) an API key for a user (admin only)",
)
async def delete_user_api_key(
    user_id: int,
    key_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Permanently revoke and delete an API key for the specified user."""
    target = await _get_user_or_404(db, user_id)
    await _api_key_svc.delete(session=db, user_id=target.id, key_id=key_id)

    await _audit_member_change(db, request, admin, "api_key_revoked", target, key_id=key_id)

    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Connected SSO identities of a user
# ---------------------------------------------------------------------------

_identity_svc = IdentityService()


@router.get(
    "/admin/users/{user_id}/identities/",
    response_model=list[UserIdentityOut],
    summary="List a user's connected SSO identities (admin only)",
)
async def list_user_identities(
    user_id: int,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> list[UserIdentityOut]:
    """Return the identity provider accounts the user can sign in with."""
    target = await _get_user_or_404(db, user_id)
    identities = await _identity_svc.list_for_user(db, target.id)
    return [UserIdentityOut.model_validate(i) for i in identities]


@router.delete(
    "/admin/users/{user_id}/identities/{identity_id}/",
    status_code=204,
    summary="Disconnect a user's SSO identity (admin only)",
)
async def delete_user_identity(
    user_id: int,
    identity_id: int,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Disconnect the identity and revoke every session signed in through it.

    Always allowed for an admin, also when it is the user's last way to sign in.
    """
    target = await _get_user_or_404(db, user_id)
    await _identity_svc.unlink(db, user_id=target.id, identity_id=identity_id, by="admin", actor_id=admin.id)
    await db.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Hermes event receivers of a user (admin manages another account's receivers)
# ---------------------------------------------------------------------------

_hermes_svc = HermesReceiverService()


@router.get(
    "/admin/users/{user_id}/hermes-receivers/",
    response_model=list[HermesReceiverOut],
    summary="List a user's Hermes receivers (admin only)",
)
async def list_user_hermes_receivers(
    user_id: int,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> list[HermesReceiverOut]:
    """The account's receivers, without tokens or secrets."""
    target = await _get_user_or_404(db, user_id)
    return [HermesReceiverOut.model_validate(r) for r in await _hermes_svc.list_for_user(db, target.id)]


@router.post(
    "/admin/users/{user_id}/hermes-receivers/",
    response_model=HermesReceiverCreated,
    status_code=201,
    summary="Create a Hermes receiver for a user (admin only, signed-in session)",
    responses={201: {"description": "Created: token, secret and hooks_config are shown once"}},
)
async def create_user_hermes_receiver(
    user_id: int,
    body: HermesReceiverCreate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> HermesReceiverCreated:
    """Create a receiver whose events are recorded as the account's. It mints a credential, so no API key may."""
    target = await _get_user_or_404(db, user_id)
    minted = await _hermes_svc.create(db, owner=target, name=body.name, actor=admin, request=request)
    return created_out(minted)


@router.patch(
    "/admin/users/{user_id}/hermes-receivers/{receiver_id}/",
    response_model=HermesReceiverPatched,
    summary="Change a user's Hermes receiver (admin only)",
)
async def update_user_hermes_receiver(
    user_id: int,
    receiver_id: int,
    body: HermesReceiverUpdate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> HermesReceiverPatched:
    """Rename or switch off with a key; rotating the secret or switching it on needs a signed-in session."""
    if body.rotate_secret or body.is_active:
        require_browser_session(admin.id)
    target = await _get_user_or_404(db, user_id)
    receiver = await _hermes_svc.get_for_user(db, target.id, receiver_id)
    secret = await _hermes_svc.update(
        db,
        receiver,
        owner=target,
        actor=admin,
        name=body.name,
        is_active=body.is_active,
        rotate_secret=body.rotate_secret,
        request=request,
    )
    return patched_out(receiver, secret)


@router.delete(
    "/admin/users/{user_id}/hermes-receivers/{receiver_id}/",
    status_code=204,
    summary="Delete a user's Hermes receiver (admin only)",
)
async def delete_user_hermes_receiver(
    user_id: int,
    receiver_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete the receiver; taking access away stays possible with an admin API key."""
    target = await _get_user_or_404(db, user_id)
    receiver = await _hermes_svc.get_for_user(db, target.id, receiver_id)
    await _hermes_svc.delete(db, receiver, owner=target, actor=admin, request=request)
    return Response(status_code=204)


async def _get_user_or_404(db: AsyncSession, user_id: int) -> User:
    """Load a user by ID or raise NotFoundError."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise NotFoundError(message="User not found")
    refuse_system_user(user)
    return user
