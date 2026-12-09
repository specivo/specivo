"""Plan tokens of the scheduling cascade: the part a caller is shown and the part only ``apply`` compares.

A preview returns a ``plan_token`` keyed (HMAC with the app secret) over what
the caller may see: the requested changes, the mode, the visible issues'
dates, parent, closed state and ``lock_version``, and the relations between
visible issues. It never covers an issue the caller may not see, so previewing
again and again says nothing about edits to hidden issues.

The hidden issues the plan loaded, and the relations that touch them, go into
a second keyed digest that is never returned. The preview keeps it in Valkey
under the actor and the token (:func:`remember_hidden`, one hour); ``apply``
compares it with the digest of what it locked (:func:`hidden_unchanged`), so
a plan whose hidden part changed since the preview is still ``plan_changed``.
A digest that is missing (expired, or never stored) counts as changed: preview
again. While Valkey cannot be reached the comparison is skipped and logged:
the visible token still pins down everything the preview showed, and a hidden
issue that would move still refuses the apply.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any

from redis.exceptions import RedisError

from specivo.core.config import get_settings
from specivo.core.redis import get_redis

logger = logging.getLogger(__name__)

#: How long ``apply`` can follow a preview before the hidden part counts as changed.
HIDDEN_DIGEST_TTL_SECONDS = 3600

_TOKEN_LABEL = b"specivo-schedule-plan"
_HIDDEN_LABEL = b"specivo-schedule-plan-hidden"


def keyed_digest(label: bytes, doc: Any) -> str:
    """An HMAC-SHA256 of *doc* (JSON) under a key derived from the app secret and *label*."""
    key = hmac.new(get_settings().secret_key.encode(), label, hashlib.sha256).digest()
    return hmac.new(key, json.dumps(doc, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()


def plan_token(doc: Any) -> str:
    """The token a preview returns, over the visible part of the plan."""
    return keyed_digest(_TOKEN_LABEL, doc)


def hidden_digest(doc: Any) -> str:
    """The digest of the hidden part of the plan, never returned to the caller."""
    return keyed_digest(_HIDDEN_LABEL, doc)


def _store_key(actor_id: int, token: str) -> str:
    return f"schedule_plan_hidden:{actor_id}:{token}"


async def remember_hidden(actor_id: int, token: str, digest: str) -> None:
    """Keep *digest* for *actor_id*'s apply of *token*; a Valkey failure is logged, never raised."""
    try:
        await (await get_redis()).set(_store_key(actor_id, token), digest, ex=HIDDEN_DIGEST_TTL_SECONDS)
    except RedisError, OSError:  # the preview stands; the apply then asks for a fresh one
        logger.warning("Could not keep the hidden part of a schedule plan", exc_info=True)


async def hidden_unchanged(actor_id: int, token: str, digest: str) -> bool:
    """Whether the hidden part of *token*'s plan is still *digest*; True (logged) while Valkey is unreachable."""
    try:
        stored = await (await get_redis()).get(_store_key(actor_id, token))
    except RedisError, OSError:
        logger.warning("Could not read the hidden part of a schedule plan; comparing the visible part only")
        return True
    return stored is not None and hmac.compare_digest(str(stored), digest)
