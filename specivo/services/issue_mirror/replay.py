"""The replay key: a second key of an integration, only for telling Specivo of open issues.

``scripts/replay_github_issues.py`` sends the open issues of a repository as
``issues`` / ``opened`` deliveries, from any machine. The webhook secret could
also sign pushes and merged pull requests, which run commit commands and merge
automation, so the script does not get it. It gets this key, which the hook
endpoint takes for new issues and nothing else.

The key is stored like the webhook secret (a ``secret_box`` token with a
purpose of its own) and returned in clear only when it is made. An integration
has at most one; making another replaces it. It goes when it is removed, when
the integration moves to another forge, and with the integration.

A delivery signed with it is cut down to the issue (:func:`replayed_payload`).
What it says about the repository is not remembered: not its id, name or
privacy. Nor can it claim that an issue was transferred, or that a private
repository is public. Its delivery id never meets one of the forge's
(:func:`replayed_delivery_id`), and it is refused for now while many new
issues wait (:func:`check_room`), so it cannot push real ones out.

What remains is the sender's word, as with the webhook secret: whoever holds
the key can invent issues, also under the id of a real one, which is then not
mirrored, and can use up the hourly budget. It has to be kept like a secret.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.constants import ISSUE_REPLAY_WAITING_MAX
from specivo.core.exceptions import AppError, ValidationError
from specivo.hooks.development import KIND_ISSUE
from specivo.models.repository import RepositoryIntegration
from specivo.models.user import User
from specivo.services.issue_mirror.budget import IS_NEW
from specivo.services.issue_mirror.intake import ACTION_OPENED
from specivo.services.issue_mirror.settings import log_mirror_event, supports_mirroring
from specivo.services.repository_delivery_retry import waiting_count

if TYPE_CHECKING:
    from starlette.requests import Request

    from specivo.hooks.providers import ForgeProvider

logger = logging.getLogger(__name__)

REPLAY_KEY_PURPOSE = "repo-integration-replay-key"
#: What a replayed delivery may say about the repository: which one it is.
_REPOSITORY_KEYS = ("id", "full_name")
_DELIVERY_PREFIX = "replay-"
_ISSUES_EVENT = "issues"
_ROOM_RETRY_SECONDS = 60


async def make_replay_key(
    session: AsyncSession, integration: RepositoryIntegration, *, actor: User, request: Request | None = None
) -> str:
    """Give *integration* a new replay key, returned in clear this once; an older one stops working at once."""
    from specivo.services.security_audit_service import AuditEvent

    if not supports_mirroring(integration.provider):
        raise ValidationError("Issues of this provider are not mirrored, so there is nothing to replay.")
    replaced = integration.replay_key_encrypted is not None
    key = secrets.token_hex(32)
    integration.replay_key_encrypted = secret_box.encrypt(key, REPLAY_KEY_PURPOSE)
    await session.flush()
    await log_mirror_event(
        session, integration, AuditEvent.ISSUE_REPLAY_KEY_CREATED, {"replaced": replaced}, actor=actor, request=request
    )
    return key


async def remove_replay_key(
    session: AsyncSession, integration: RepositoryIntegration, *, actor: User, request: Request | None = None
) -> None:
    """Take the replay key away; it stops working at once. Does nothing without one."""
    from specivo.services.security_audit_service import AuditEvent

    if integration.replay_key_encrypted is None:
        return
    integration.replay_key_encrypted = None
    await session.flush()
    await log_mirror_event(session, integration, AuditEvent.ISSUE_REPLAY_KEY_REMOVED, {}, actor=actor, request=request)


def replay_key(integration: RepositoryIntegration) -> str | None:
    """The key in clear, to check a signature with; None without one, or when it cannot be read any more."""
    if integration.replay_key_encrypted is None:
        return None
    try:
        return secret_box.decrypt(integration.replay_key_encrypted, REPLAY_KEY_PURPOSE)
    except secret_box.SecretUnreadableError:
        logger.warning("Replay key of integration %d unreadable (SECRET_KEY changed?); make a new one", integration.id)
        return None


def replayed_payload(provider: ForgeProvider, event: str, payload: Any) -> dict[str, Any] | None:
    """The part of a delivery signed with the replay key that counts; None when the key is not good for it."""
    if provider.event_kind(event) != KIND_ISSUE or not isinstance(payload, dict):
        return None
    if payload.get("action") != ACTION_OPENED or "comment" in payload:
        return None
    repository = payload.get("repository")
    said = repository if isinstance(repository, dict) else {}
    named = {key: said[key] for key in _REPOSITORY_KEYS if key in said}
    if said.get("private") is True:
        # Only this way round: else what the forge's own deliveries said decides.
        named["private"] = True
    return {"action": ACTION_OPENED, "issue": payload.get("issue"), "repository": named}


def replayed_delivery_id(delivery_id: str) -> str:
    """The id to store: the header is not signed, so it must not name a delivery of the forge."""
    if delivery_id.startswith(_DELIVERY_PREFIX):
        return delivery_id
    return _DELIVERY_PREFIX + hashlib.sha256(delivery_id.encode()).hexdigest()


async def check_room(session: AsyncSession, integration: RepositoryIntegration) -> None:
    """429 while :data:`ISSUE_REPLAY_WAITING_MAX` new issues of *integration* wait to be processed."""
    waiting = await waiting_count(session, integration.id, _ISSUES_EVENT, cap=ISSUE_REPLAY_WAITING_MAX, line=IS_NEW)
    if waiting >= ISSUE_REPLAY_WAITING_MAX:
        raise AppError(
            code="too_many_waiting",
            message="Many new issues of this repository wait already; replay more of them later.",
            status_code=429,
            headers={"Retry-After": str(_ROOM_RETRY_SECONDS)},
        )
