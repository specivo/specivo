"""Request checks shared by the JSON API routers (``specivo.api.v1`` and its ``admin`` package)."""

from __future__ import annotations

from fastapi import Request

from specivo.core.exceptions import AppError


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
