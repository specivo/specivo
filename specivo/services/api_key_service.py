"""API key service: creation, authentication, listing, deactivation, deletion.

Key design decisions:
- Raw keys are generated with a "spv_" prefix for brand recognition.
- Only SHA-256 hashes are stored; raw keys shown once at creation.
- key_prefix (first 12 chars of raw key) is stored for identification in UIs.
- last_used_at is debounced: updated at most once per 60 seconds per key.
- IP allowlist validation uses the ipaddress stdlib module.
- ``sso.allow_api_keys_for_sso_users`` off: a user who signs in only through
  SSO (no password, at least one connected identity) can neither create keys
  nor use the ones they hold (403 ``api_keys_not_allowed_for_sso_users``).
  Service accounts and users with a password are never affected.
- A project limit (``scopes``) is validated and resolved to project ids at
  creation; see ``specivo.services.api_key_scope``.
"""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
from datetime import datetime
from typing import cast

from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.account_status import require_api_key_account
from specivo.core.constants import API_KEY_ENTROPY_BYTES, API_KEY_MAX_PER_USER, API_KEY_PREFIX
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.schemas.auth import ApiKeyScopes, parse_api_key_scopes
from specivo.services.anonymous_user_service import AnonymousUserProtectedError
from specivo.services.api_key_minting import bounds_for_new_key, refuse_key_reenabling
from specivo.services.api_key_scope import UnknownScopeProjectError, resolve_scope_for_creation
from specivo.services.auth_utils import is_sso_only_user

# Debounce interval for last_used_at updates
_DEBOUNCE_SECONDS = 60


def _hash_key(raw: str) -> str:
    """Return the SHA-256 hex digest of a raw API key string."""
    return hashlib.sha256(raw.encode()).hexdigest()


def _generate_raw_key() -> str:
    """Generate a cryptographically random API key with 'spv_' prefix."""
    return API_KEY_PREFIX + secrets.token_urlsafe(API_KEY_ENTROPY_BYTES)


class ApiKeyRefusedError(AppError):
    """A key that exists was refused: inactive, expired, used from an address its allowlist forbids, or
    held by an account that may not use keys (deactivated or system: answered as ``api_key_invalid``;
    signing in only through SSO while keys are off for it).

    Carries the key's id for the audit row (``details["api_key_id"]``) and
    its throttle key; the response never shows it. An unknown key is a plain
    ``api_key_invalid`` :class:`AppError`, with no id.
    """

    def __init__(self, code: str, message: str, *, api_key_id: int, status_code: int = 401) -> None:
        super().__init__(code=code, message=message, status_code=status_code)
        self.api_key_id = api_key_id


def refused_api_key_id(exc: Exception) -> int | None:
    """The id of the key *exc* refused, when it names one that exists; else None."""
    return exc.api_key_id if isinstance(exc, ApiKeyRefusedError) else None


def _ip_allowed(ip_allowlist: list, client_ip: str | None) -> bool:
    """Whether *client_ip* is in the non-empty *ip_allowlist*; an unknown or unparseable address is not."""
    if client_ip is None:
        return False
    try:
        client_addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for cidr in ip_allowlist:
        try:
            if client_addr in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _check_ip_allowlist(key: ApiKey, client_ip: str | None) -> None:
    """Raise :class:`ApiKeyRefusedError` (403) unless *client_ip* may use *key*.

    When the key has no allowlist, any address is allowed. When the client's
    address is unknown, a key with an allowlist is refused (fail closed).
    """
    if not key.ip_allowlist or _ip_allowed(key.ip_allowlist, client_ip):
        return
    raise ApiKeyRefusedError(
        code="api_key_ip_forbidden",
        message=_("Client IP not allowed by key allowlist"),
        status_code=403,
        api_key_id=key.id,
    )


def sso_api_keys_refused_error() -> AppError:
    """The refusal for a user who signs in only through SSO while their API keys are turned off."""
    return AppError(
        code="api_keys_not_allowed_for_sso_users",
        message=_(
            "API keys are turned off for accounts that sign in through single sign-on. "
            "Ask an administrator if you need one."
        ),
        status_code=403,
    )


async def sso_api_keys_refused(session: AsyncSession, user: User) -> bool:
    """``True`` when ``user`` may not hold working API keys under ``sso.allow_api_keys_for_sso_users``.

    Only an SSO-only account (:func:`is_sso_only_user`: no password and at
    least one connected identity) is concerned, and only while the setting is
    off. A service account or a password user costs no query.
    """
    if user.is_service_account or user.password_hash:
        return False
    from specivo.services.sso.auth_settings import get_auth_settings

    if (await get_auth_settings(session)).allow_api_keys_for_sso_users:
        return False
    return await is_sso_only_user(session, user)


async def check_key_usable(
    session: AsyncSession, key: ApiKey, user: User, client_ip: str | None, *, check_ip: bool = True
) -> None:
    """Raise :class:`ApiKeyRefusedError` unless *user* may use *key* now, from *client_ip*.

    The checks of :meth:`ApiKeyService.authenticate` once the key is found:
    active, not expired, the IP allowlist (skipped when not *check_ip*: a
    caller with no client address to check), an account that may use keys,
    and the SSO policy for keys. Also run again late in a long request
    (``specivo.services.request_credentials``).
    """
    if not key.is_active:
        raise ApiKeyRefusedError(code="api_key_inactive", message=_("API key is inactive"), api_key_id=key.id)

    if key.expires_at is not None and key.expires_at < utcnow():
        raise ApiKeyRefusedError(code="api_key_expired", message=_("API key has expired"), api_key_id=key.id)

    if check_ip:
        _check_ip_allowlist(key, client_ip)

    try:
        # Locked accounts keep their keys; deactivated and system accounts are refused.
        require_api_key_account(user)
        if await sso_api_keys_refused(session, user):
            raise sso_api_keys_refused_error()
    except AppError as exc:
        # The same answer, naming the key for the audit row only.
        raise ApiKeyRefusedError(
            code=exc.code, message=exc.message, status_code=exc.status_code, api_key_id=key.id
        ) from None


class ApiKeyService:
    """Stateless service class — all state lives in the DB session."""

    async def _key_count(self, session: AsyncSession, user_id: int) -> int:
        """Return how many keys *user_id* holds, active and inactive."""
        return int((await session.execute(select(func.count()).where(ApiKey.user_id == user_id))).scalar_one())

    async def create_key(
        self,
        session: AsyncSession,
        user_id: int,
        name: str,
        scopes: ApiKeyScopes | dict | None = None,
        expires_at: datetime | None = None,
        ip_allowlist: list[str] | None = None,
        *,
        check_scope_access: bool = True,
    ) -> tuple[ApiKey, str]:
        """Create a new API key for *user_id*.

        Returns *(model, raw_key)*. The raw key is shown once and never
        retrievable again — callers must return it to the user immediately.

        *scopes* limits the key to some projects (``{"projects": [...]}``, by
        key or id) and is stored as ``{"projects": [ids]}``. Anything else
        than None or that shape, and a project that does not exist, raise
        ``ValidationError`` on ``scopes``. With *check_scope_access* (self
        service) each project must also be visible to the owner; the admin
        route turns it off, since a service account may be given membership
        later. A key never exceeds its owner's roles either way.

        A user holds at most ``API_KEY_MAX_PER_USER`` keys, active or not
        (422 ``api_key_limit``). A call through one of the owner's keys gets a
        key bounded by it, and a service account none at all
        (``specivo.services.api_key_minting``).
        """
        owner = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if owner is not None and owner.is_system_principal:
            raise AnonymousUserProtectedError("System accounts cannot hold API keys.")
        if owner is not None and await sso_api_keys_refused(session, owner):
            raise sso_api_keys_refused_error()
        if owner is not None:
            # Through a key: never outliving or outreaching it (api_key_minting).
            expires_at, ip_allowlist = await bounds_for_new_key(session, owner, expires_at, ip_allowlist)

        if await self._key_count(session, user_id) >= API_KEY_MAX_PER_USER:
            raise AppError(
                code="api_key_limit",
                message=_(
                    "This account has reached the limit of {limit} API keys. Delete keys it no longer needs."
                ).format(limit=API_KEY_MAX_PER_USER),
                status_code=422,
            )

        stored_scopes = await self._resolve_scopes(session, scopes, owner, check_access=check_scope_access)

        raw_key = _generate_raw_key()
        key_hash = _hash_key(raw_key)
        # Store first 12 characters for display identification
        key_prefix = raw_key[:12]

        record = ApiKey(
            user_id=user_id,
            name=name,
            key_prefix=key_prefix,
            key_hash=key_hash,
            scopes=stored_scopes,
            expires_at=expires_at,
            ip_allowlist=ip_allowlist,
            is_active=True,
        )
        session.add(record)
        await session.flush()
        return record, raw_key

    async def _resolve_scopes(
        self, session: AsyncSession, scopes: ApiKeyScopes | dict | None, owner: User | None, *, check_access: bool
    ) -> dict | None:
        """Validate a new key's project limit and return what to store: ``{"projects": [ids]}`` or None."""
        try:
            parsed = parse_api_key_scopes(scopes)
        except ValueError as exc:
            raise ValidationError(str(exc), field="scopes") from None
        if parsed is None:
            return None
        try:
            ids = await resolve_scope_for_creation(session, parsed.projects, owner, check_access=check_access)
        except UnknownScopeProjectError as exc:
            raise ValidationError(
                _('There is no project "{project}" that this key can be limited to.').format(project=exc.entry),
                field="scopes",
            ) from None
        return {"projects": ids}

    async def authenticate(
        self,
        session: AsyncSession,
        raw_key: str,
        client_ip: str | None = None,
        *,
        touch: bool = True,
    ) -> tuple[User, ApiKey]:
        """Authenticate by raw API key. Returns (User, ApiKey).

        Checks: is_active, expires_at, ip_allowlist, user status.
        Updates last_used_at with a 60-second debounce, unless not *touch*
        (a check that is not a use of the key, such as an open stream's recheck).
        Raises AppError(401) on any auth failure.

        Uses a single JOIN query to load both ApiKey and User in one
        round-trip (previously two sequential queries).
        """
        key_hash = _hash_key(raw_key)

        stmt = select(ApiKey, User).join(User, ApiKey.user_id == User.id).where(ApiKey.key_hash == key_hash)
        result = await session.execute(stmt)
        row = result.one_or_none()

        if row is None:
            raise AppError(
                code="api_key_invalid",
                message=_("Invalid API key"),
                status_code=401,
            )

        key, user = row
        await check_key_usable(session, key, user, client_ip)

        # Debounced last_used_at update: skip if updated within the last 60s
        now = utcnow()
        if touch and (key.last_used_at is None or (now - key.last_used_at).total_seconds() >= _DEBOUNCE_SECONDS):
            key.last_used_at = now
            # Also update user-level timestamp (shown as "Last API call" for service accounts)
            user.last_login_at = now
            await session.flush()

        return user, key

    async def list_keys(self, session: AsyncSession, user_id: int) -> list[ApiKey]:
        """Return all API keys for *user_id*, ordered newest first.

        Never returns raw key or hash — callers use ApiKeyOut schema.
        """
        stmt = select(ApiKey).where(ApiKey.user_id == user_id).order_by(ApiKey.created_at.desc())
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def update_key(
        self,
        session: AsyncSession,
        user_id: int,
        key_id: int,
        is_active: bool,
    ) -> ApiKey:
        """Update is_active on an API key owned by *user_id*.

        Raises NotFoundError if the key does not exist or belongs to another user,
        and 403 ``api_key_not_allowed`` when a call through an API key switches
        an inactive key back on.
        """
        stmt = select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user_id)
        result = await session.execute(stmt)
        key = result.scalar_one_or_none()
        if key is None:
            raise NotFoundError(message=_("API key not found"))
        refuse_key_reenabling(key, is_active)
        key.is_active = is_active
        await session.flush()
        return key

    async def deactivate(self, session: AsyncSession, user_id: int, key_id: int) -> None:
        """Soft-deactivate an API key (sets is_active=False)."""
        await self.update_key(session, user_id, key_id, is_active=False)

    async def deactivate_all(self, session: AsyncSession, user_id: int) -> int:
        """Switch off every active API key of *user_id*; returns how many were switched off.

        The keys are kept (not deleted), so their audit trail stays readable.
        """
        stmt = update(ApiKey).where(ApiKey.user_id == user_id, ApiKey.is_active.is_(True)).values(is_active=False)
        result = await session.execute(stmt, execution_options={"synchronize_session": "fetch"})
        await session.flush()
        # execute() is typed as returning Result; an UPDATE yields a CursorResult at runtime.
        return int(cast(CursorResult, result).rowcount or 0)

    async def delete(self, session: AsyncSession, user_id: int, key_id: int) -> None:
        """Hard-delete an API key owned by *user_id*.

        Raises NotFoundError if the key does not exist or belongs to another user.
        """
        stmt = select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user_id)
        result = await session.execute(stmt)
        key = result.scalar_one_or_none()
        if key is None:
            raise NotFoundError(message=_("API key not found"))
        stmt_del = delete(ApiKey).where(ApiKey.id == key_id)
        await session.execute(stmt_del)
        await session.flush()
