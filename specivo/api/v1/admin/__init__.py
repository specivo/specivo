"""Admin API sub-package — shared dependencies."""

from __future__ import annotations

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.api_key_scope import is_global_admin
from specivo.services.browser_session import require_browser_session


async def require_global_admin(db: AsyncSession, user: User, message: str = "Admin access required") -> None:
    """Raise 403 unless *user* holds instance-wide admin rights in this call (``is_global_admin``).

    An administrator agent working for a person who is not an administrator
    is refused with 403 ``on_behalf_of_not_permitted``, audited
    (``acting_principal.refuse_held_back_admin``); anyone else who is not a
    global admin with a plain 403.
    """
    if is_global_admin(user):
        return
    await acting_principal.refuse_held_back_admin(db, user)
    raise PermissionDeniedError(message)


async def require_admin_api(current_user: User = Depends(get_current_user), db: AsyncSession = DB_SESSION) -> User:
    """Dependency: raise 403 if the current user is not an admin (:func:`require_global_admin`).

    An admin authenticated with a project-limited API key is refused: the
    admin API reaches the whole instance (``specivo.services.api_key_scope``).
    So is an administrator agent working for a non-admin person.
    """
    await require_global_admin(db, current_user)
    return current_user


def refuse_api_key(request: Request) -> None:
    """Raise 403 ``api_key_not_allowed`` when this request authenticated with an API key.

    ``get_current_user`` sets ``request.state.api_key_id`` for API-key auth only.
    """
    if getattr(request.state, "api_key_id", None) is not None:
        raise AppError(
            code="api_key_not_allowed",
            message="This change needs a signed-in session; API keys cannot make it",
            status_code=403,
        )


def require_admin_session_api(
    current_user: User = Depends(require_admin_api),
) -> User:
    """Dependency: an admin signed in with a browser session, never with an API key or a login token.

    For every admin action that hands out a way to sign in or to act as
    someone: the SSO configuration (providers, group mappings, sign-in
    settings), setting a password (reset, or a new user created with one),
    unlocking or reactivating an account, and minting or re-enabling API keys
    or credentials for other users. A leaked admin key must not be able to
    turn itself into a session (reset another admin's password, then sign
    in) or register a rogue identity provider that maps its users to admins.
    Taking access away (lock, deactivate, revoke) stays key-accessible, so
    incident automation keeps working. A login token (Bearer, or replayed as
    the session cookie without its browser binding) is refused like a key:
    a script that holds the token is not the administrator at the browser.
    """
    require_browser_session(current_user.id)
    return current_user
