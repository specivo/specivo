"""The one guard of every act reserved to a person at the browser.

A browser session is the ``access_token`` cookie plus the ``browser_binding``
cookie its sign-in set (``specivo.core.browser_binding``,
``specivo.core.security.authenticate_request``). An API key (REST or MCP) and
a login token, sent as a Bearer header or replayed by a script as the cookie
with a CSRF token from any GET, are refused alike. The session-only actions:
the session-only admin API (``require_admin_session_api``) and admin pages
(``require_admin_session``), creating an account with a password and
rotating or switching on a Hermes receiver, turning calendar feeds on,
revoking another person's calendar feeds; the transcript redact, purge and
undo and the redaction reads use the same test through
``acting_principal.in_browser``.
"""

from __future__ import annotations

from specivo.core.exceptions import AppError
from specivo.services import acting_principal

CODE = "api_key_not_allowed"
MESSAGE = "This change needs a signed-in browser session; API keys and login tokens cannot make it"


def require_browser_session(user_id: int, message: str = MESSAGE) -> None:
    """403 ``api_key_not_allowed`` with *message* unless *user_id* acts in a browser session.

    Anything but a browser session is refused (``acting_principal.through_key_or_token``).
    Code with no request (no principal, nobody signed in) is not judged here.
    """
    if acting_principal.through_key_or_token(user_id):
        raise AppError(code=CODE, message=message, status_code=403)
