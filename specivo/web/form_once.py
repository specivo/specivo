"""A form that must not count twice: a double click, or the page sent again by going back and forward.

The page puts a fresh :func:`new_token` into the form, and the handler makes
the change inside :func:`once`: the second time it is refused, whether the
first is stored yet or not. A change that was refused does not count. The browser holds back a second click itself
(``frontend/js/modules/submit-once.js``); this is for what gets past it.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from specivo.core import cooldown
from specivo.core.exceptions import AppError

#: The hidden field.
FIELD = "form_token"
#: Longer than anybody leaves a form open to send it again by accident.
_SECONDS = 24 * 3600


def new_token() -> str:
    return secrets.token_urlsafe(16)


@asynccontextmanager
async def once(user_id: int, token: str, message: str) -> AsyncIterator[None]:
    """409 with *message* when *user_id* sent the form with this *token* before. Without a token nothing is held back.

    Without Valkey it counts as the first time (:func:`~specivo.core.cooldown.claim`).
    """
    if not token:
        yield
        return
    digest = hashlib.sha256(token.encode()).hexdigest()
    key = f"form_once:{user_id}:{digest}"
    if await cooldown.claim(key, _SECONDS) is not None:
        raise AppError(code="form_sent_twice", message=message, status_code=409)
    try:
        yield
    except BaseException:
        await cooldown.release(key)
        raise
