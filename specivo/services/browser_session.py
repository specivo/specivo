"""The one guard of every act reserved to a person at the browser.

A browser session is the ``access_token`` cookie plus the ``browser_binding``
cookie its sign-in set (``specivo.core.browser_binding``,
``specivo.core.security.authenticate_request``). An API key (REST or MCP) and
a login token, sent as a Bearer header or replayed by a script as the cookie
with a CSRF token from any GET, are refused alike. The session-only actions:
the session-only admin API (``require_admin_session_api``) and admin pages
(``require_admin_session``), creating an account with a password and
rotating or switching on a Hermes receiver, turning calendar feeds on,
revoking another person's calendar feeds, creating or rotating one's own
feed, and starting an SSO link or reauth. The transcript redact, purge and
undo and the redaction reads use the same test through
``acting_principal.in_browser``; link confirmation and the agent
confirmation setting through ``acting_principal.through_key_or_token``.

Deliberately key-only (a login token passes): minting one's own API keys,
the rules against a key granting rights or widening access
(``key_self_grant``, ``key_access_widening``, ``api_key_minting``, project
privacy settings), transcript verify and the realtime ticket.
"""

from __future__ import annotations

from specivo.core.exceptions import AppError
from specivo.services import acting_principal

CODE = "api_key_not_allowed"
MESSAGE = "This change needs a browser session: sign in again in the browser. API keys and login tokens cannot make it"


def require_browser_session(user_id: int, message: str = MESSAGE, *, in_request: bool = True) -> None:
    """403 ``api_key_not_allowed`` with *message* unless *user_id* acts in a browser session.

    In a request (route dependencies, the default) it fails closed: only
    ``acting_principal.in_browser`` passes. Services that code with no request
    also calls (a command, a task) pass ``in_request=False``: then only an API
    key or a login token is refused (``acting_principal.through_key_or_token``),
    and code with no principal and nobody signed in is not judged here.
    """
    refused = not acting_principal.in_browser(user_id) if in_request else acting_principal.through_key_or_token(user_id)
    if refused:
        raise AppError(code=CODE, message=message, status_code=403)
