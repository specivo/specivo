"""What a key may do to its own account's keys: a key never mints a key that outlives or outreaches it.

A request authenticated with an API key (REST or MCP) that creates a key for
its own account (``POST /my/api-keys/``) gets a key bounded by the calling
key:

- ``expires_at`` no later than the calling key's. Left out, the new key
  takes the calling key's expiry; a later one is 422 ``validation_error`` on
  ``expires_at``.
- ``ip_allowlist`` inside the calling key's. Left out (or empty), the new key
  takes the calling key's allowlist; an entry outside every network of it is
  422 ``validation_error`` on ``ip_allowlist``.

Otherwise a leaked key with an expiry or an allowlist could mint one without
either, and the new key would outlive revoking the leaked one.

A service account mints no key for itself through a key at all (403
``api_key_not_allowed``): its keys come from an administrator signed in
(``POST /admin/users/{id}/api-keys/`` is session-only). And a key cannot switch
a deactivated key of its account back on (403 ``api_key_not_allowed``):
re-enabling is a session's act, like re-enabling another account's keys is for
an administrator. Switching keys off stays key-accessible.

A signed-in session (or code with no API key principal) is not bounded.
"""

from __future__ import annotations

import ipaddress
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.auth import ApiKey
from specivo.services import acting_principal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

CODE = "api_key_not_allowed"

type Network = ipaddress.IPv4Network | ipaddress.IPv6Network


async def calling_key(session: AsyncSession, user_id: int) -> ApiKey | None:
    """The API key the current call of *user_id* authenticated with, or None (a session, or no request)."""
    principal = acting_principal.principal_for(user_id)
    if principal is None or principal.api_key_id is None:
        return None
    return await session.get(ApiKey, principal.api_key_id)


def _aware(value: datetime) -> datetime:
    """*value* with UTC assumed when it carries no time zone (a JSON timestamp without an offset)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def bounded_expiry(limit: datetime | None, requested: datetime | None) -> datetime | None:
    """The expiry of a key minted under a key expiring at *limit* (see the module docstring)."""
    if limit is None:
        return requested
    if requested is None:
        return limit
    if _aware(requested) > _aware(limit):
        raise ValidationError(
            _("A key cannot create a key that expires later than itself."),
            field="expires_at",
        )
    return requested


def _network(entry: object) -> Network | None:
    try:
        return ipaddress.ip_network(str(entry), strict=False)
    except ValueError:
        return None


def _inside(entry: object, limits: list[Network]) -> bool:
    network = _network(entry)
    if network is None:
        return False
    # Inside a network: both ends of the range are in it (an address of another IP version never is).
    return any(network.network_address in limit and network.broadcast_address in limit for limit in limits)


def bounded_allowlist(limit: list[str] | None, requested: list[str] | None) -> list[str] | None:
    """The IP allowlist of a key minted under a key allowed from *limit* (see the module docstring)."""
    if not limit:
        return requested
    if not requested:
        return [str(entry) for entry in limit]
    limits = [network for network in (_network(entry) for entry in limit) if network is not None]
    if not all(_inside(entry, limits) for entry in requested):
        raise ValidationError(
            _("A key cannot create a key that may be used from addresses it may not be used from itself."),
            field="ip_allowlist",
        )
    return requested


def _refusal(message: str) -> AppError:
    return AppError(code=CODE, message=message, status_code=403)


async def bounds_for_new_key(
    session: AsyncSession, owner: User, expires_at: datetime | None, ip_allowlist: list[str] | None
) -> tuple[datetime | None, list[str] | None]:
    """The ``expires_at`` and ``ip_allowlist`` a new key of *owner* gets in this call (see the module docstring)."""
    key = await calling_key(session, owner.id)
    if key is None:
        return expires_at, ip_allowlist
    if owner.is_service_account:
        raise _refusal(_("An agent's API key cannot create API keys; an administrator signed in creates them."))
    return bounded_expiry(key.expires_at, expires_at), bounded_allowlist(key.ip_allowlist, ip_allowlist)


def refuse_key_reenabling(key: ApiKey, is_active: bool) -> None:
    """403 ``api_key_not_allowed`` when a call through an API key switches *key*, now off, back on."""
    if not is_active or key.is_active:
        return
    principal = acting_principal.principal_for(key.user_id)
    if principal is not None and principal.api_key_id is not None:
        raise _refusal(_("An API key cannot switch an API key back on; sign in to do it."))
