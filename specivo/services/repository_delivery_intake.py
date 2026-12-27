"""Receiving repository webhook deliveries: store each once, and queue it for processing.

The hook endpoint (``specivo.hooks.router``) calls :func:`record_delivery`
after it checked size, integration, rate limit and signature; the row is
inserted with ``ON CONFLICT DO NOTHING``, so a delivery id seen before is a
duplicate and changes nothing. Accepted rows are queued with
:func:`queue_processing` after commit; processing is
``specivo.services.repository_hooks.process_delivery``.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import REPOSITORY_SWEEP_AGE_SECONDS
from specivo.core.utils import utcnow
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    DELIVERY_FAILED,
    DELIVERY_IGNORED,
    RepositoryDelivery,
    RepositoryIntegration,
)
from specivo.services.repository_delivery_result import cut_detail
from specivo.services.repository_delivery_retry import REDELIVERABLE_REASONS

if TYPE_CHECKING:
    from specivo.hooks.providers import ForgeProvider

logger = logging.getLogger(__name__)

_EVENT_MAX_LENGTH = 50
#: Arrays and objects nested deeper than this make a body unparsable (forges nest about ten deep).
PAYLOAD_MAX_DEPTH = 512
#: A NUL or a lone surrogate, which PostgreSQL text cannot hold, and their JSON escapes
#: (an encoded surrogate pair also matches, which only costs a walk).
_UNSTORABLE_CHARS = re.compile("[\x00\ud800-\udfff]")
_UNSTORABLE_ESCAPE = re.compile(r"\\u(?:0000|[dD][89a-fA-F])")
# Per-commit lists that can be large and are not needed afterwards.
_PRUNED_COMMIT_KEYS = ("added", "removed", "modified")


def prune_payload(payload: dict[str, Any], *, issue_text: bool = True) -> dict[str, Any]:
    """The payload as stored on the delivery: no per-commit file lists, no NUL characters.

    PostgreSQL refuses ``\\u0000`` and lone surrogates in ``jsonb``, and a
    signed body may hold them, so they are dropped from every string and key. Without *issue_text* the
    ``issue`` object goes too: an event of another kind never reads it, and a
    captured ``issues`` body sent under another event name must not keep
    someone else's text.
    """
    pruned = without_unstorable_text(payload)
    if not issue_text:
        # "changes" holds the text before an edit, and the other issue of a transfer.
        pruned.pop("issue", None)
        pruned.pop("changes", None)
    for key in ("commits",):
        if isinstance(pruned.get(key), list):
            pruned[key] = [_prune_commit(c) for c in pruned[key]]
    if isinstance(pruned.get("head_commit"), dict):
        pruned["head_commit"] = _prune_commit(pruned["head_commit"])
    return pruned


def decode_payload(body: bytes) -> Any:
    """The body's JSON, or None when it is not JSON PostgreSQL could store.

    ``NaN`` and ``Infinity`` (also a number too large for a float) have no
    ``jsonb`` form, and neither has nesting deeper than
    :data:`PAYLOAD_MAX_DEPTH`, which no forge sends; such a body is read as
    unparsable, so the delivery fails with a 400 instead of a 500.
    """
    try:
        payload = json.loads(body, parse_constant=_no_constant, parse_float=_finite_float)
    except ValueError, UnicodeDecodeError, RecursionError:
        return None
    return None if _too_deep(payload, PAYLOAD_MAX_DEPTH) else payload


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} has no JSON value")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("a number too large for a float")
    return value


def _too_deep(payload: Any, limit: int) -> bool:
    """Whether *payload* nests deeper than *limit* arrays and objects; walked with a stack."""
    stack: list[tuple[Any, int]] = [(payload, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict | list):
            if depth > limit:
                return True
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return False


def without_unstorable_text(payload: dict[str, Any]) -> dict[str, Any]:
    """A copy of *payload* without NUL characters and lone surrogates in any string or key.

    PostgreSQL refuses both in ``jsonb`` and text, and a JSON body may hold
    them as ``\\u0000`` or an unpaired ``\\ud800``. When the encoded payload
    shows neither escape, the copy is shallow. A NUL that only joins two keys
    into one keeps the last value. Walked with a stack, not recursion.
    """
    if not _UNSTORABLE_ESCAPE.search(json.dumps(payload)):
        return dict(payload)
    root: list[Any] = [payload]
    stack: list[tuple[Any, Any]] = [(root, 0)]
    while stack:
        container, key = stack.pop()
        item = container[key]
        if isinstance(item, str):
            container[key] = _UNSTORABLE_CHARS.sub("", item)
        elif isinstance(item, dict):
            copy = {_UNSTORABLE_CHARS.sub("", k): v for k, v in item.items()}
            container[key] = copy
            stack.extend((copy, k) for k in copy)
        elif isinstance(item, list):
            items = list(item)
            container[key] = items
            stack.extend((items, i) for i in range(len(items)))
    stored: dict[str, Any] = root[0]
    return stored


def _prune_commit(commit: Any) -> Any:
    if not isinstance(commit, dict):
        return commit
    return {k: v for k, v in commit.items() if k not in _PRUNED_COMMIT_KEYS}


def other_repository(provider: ForgeProvider, integration: RepositoryIntegration, payload: dict) -> str | None:
    """Why *payload* is not about the integration's repository as it is now, or None when it is.

    When the forge's repository id is known on both sides, it decides: the same
    id under another name is the repository renamed (``issue_mirror.rename``
    follows it). Else a missing or different repository name (case ignored) is
    another repository. The endpoint asks it of a new delivery, and issue
    processing asks it again, since the address may change while a delivery waits.
    """
    from specivo.hooks.providers.base import repository_id

    repo = provider.repo_full_name(payload)
    repo_id = repository_id(payload)
    ids_known = integration.external_repo_id is not None and repo_id is not None
    same_id = ids_known and repo_id == integration.external_repo_id
    if repo is None or (repo.lower() != integration.repo_full_name.lower() and not same_id):
        return f"The payload names repository {repo or '(none)'}, not {integration.repo_full_name}."
    if ids_known and not same_id:
        return (
            f"The payload names repository id {repo_id}, not the connected repository's {integration.external_repo_id}."
        )
    return None


async def find_integration(session: AsyncSession, provider: str, public_id: Any) -> RepositoryIntegration | None:
    """The active integration for this hook URL, or None."""
    stmt = select(RepositoryIntegration).where(
        RepositoryIntegration.public_id == public_id,
        RepositoryIntegration.provider == provider,
        RepositoryIntegration.is_active.is_(True),
    )
    return (await session.execute(stmt)).scalar_one_or_none()


def _reads_issue(integration: RepositoryIntegration, event: str) -> bool:
    """Whether processing a delivery of *event* reads the payload's ``issue`` object (issue events only)."""
    from specivo.hooks.development import KIND_ISSUE
    from specivo.hooks.providers import get_provider

    return get_provider(integration.provider).event_kind(event) == KIND_ISSUE


@dataclass(frozen=True, slots=True)
class RepositoryFacts:
    """What a verified delivery says about the connected repository, None for what it does not say.

    ``external_id`` (from a ping or an issues delivery) is kept if none is
    stored yet; ``private`` (any delivery's ``repository.private``) replaces
    the stored value; ``named_at`` (when the forge last changed a repository
    named as the integration names it) moves ``external_repo_named_at`` forward.
    """

    external_id: str | None = None
    private: bool | None = None
    named_at: datetime | None = None

    def values(self) -> dict[str, Any]:
        """The columns of the integration to update."""
        values: dict[str, Any] = {}
        if self.external_id is not None:
            values["external_repo_id"] = func.coalesce(RepositoryIntegration.external_repo_id, self.external_id)
        if self.private is not None:
            values["external_repo_private"] = self.private
        if self.named_at is not None:
            # GREATEST leaves NULLs out.
            values["external_repo_named_at"] = func.greatest(
                RepositoryIntegration.external_repo_named_at, self.named_at
            )
        return values


async def _id_is_taken(session: AsyncSession, integration: RepositoryIntegration, external_id: str | None) -> bool:
    """Whether another connection of the project is known to be the repository *external_id*.

    The id is only the sender's word, so the first connection that said it keeps it.
    """
    from specivo.services.issue_mirror.text import mirror_host

    if external_id is None or integration.external_repo_id is not None:
        return False
    urls = await session.scalars(
        select(RepositoryIntegration.repo_url).where(
            RepositoryIntegration.project_id == integration.project_id,
            RepositoryIntegration.provider == integration.provider,
            RepositoryIntegration.external_repo_id == external_id,
            RepositoryIntegration.id != integration.id,
        )
    )
    host = mirror_host(integration.provider, integration.repo_url)
    taken = any(mirror_host(integration.provider, url) == host for url in urls)
    if taken:
        logger.warning("Integration %d names the repository id of another connection of its project", integration.id)
    return taken


async def record_delivery(
    session: AsyncSession,
    integration: RepositoryIntegration,
    *,
    delivery_id: str,
    event: str,
    status: str,
    payload: dict[str, Any] | None,
    detail: str | None = None,
    reason: str | None = None,
    repository: RepositoryFacts | None = None,
) -> int | None:
    """Insert the delivery; returns its row id, or None when the delivery id was seen before.

    A redelivery of a delivery whose processing failed, or that was dropped
    unjudged while it waited (the backlog was full, mirroring was off), is
    accepted again, with its payload and its retry counters started over.

    Also marks the integration as having received a delivery now, and stores
    the *repository* facts of a verified delivery, in the same ``UPDATE``.
    """
    now = utcnow()
    accepted = status == DELIVERY_ACCEPTED
    stored_payload = None if payload is None else prune_payload(payload, issue_text=_reads_issue(integration, event))
    first_due = now + timedelta(seconds=REPOSITORY_SWEEP_AGE_SECONDS) if accepted else None
    stmt = (
        pg_insert(RepositoryDelivery)
        .values(
            integration_id=integration.id,
            delivery_id=delivery_id,
            provider=integration.provider,
            event=event[:_EVENT_MAX_LENGTH],
            status=status,
            detail=cut_detail(detail),
            reason=reason,
            payload=stored_payload,
            received_at=now,
            processed_at=None if accepted else now,
            next_attempt_at=first_due,
        )
        .on_conflict_do_nothing(constraint="uq_repository_deliveries_integration_delivery")
        .returning(RepositoryDelivery.id)
    )
    row_id = (await session.execute(stmt)).scalar_one_or_none()
    if row_id is None and status == DELIVERY_ACCEPTED:
        # A forge redelivers with the same id. A delivery whose processing
        # failed (a deadlock, a lost connection), or that was dropped without
        # being judged, gets another go instead of being answered as a
        # duplicate for ever.
        row_id = (
            await session.execute(
                update(RepositoryDelivery)
                .where(
                    RepositoryDelivery.integration_id == integration.id,
                    RepositoryDelivery.delivery_id == delivery_id,
                    or_(
                        RepositoryDelivery.status == DELIVERY_FAILED,
                        and_(
                            RepositoryDelivery.status == DELIVERY_IGNORED,
                            RepositoryDelivery.reason.in_(REDELIVERABLE_REASONS),
                        ),
                    ),
                )
                .values(
                    status=DELIVERY_ACCEPTED,
                    detail=None,
                    reason=None,
                    payload=stored_payload,
                    processed_at=None,
                    received_at=now,
                    attempts=0,
                    next_attempt_at=first_due,
                )
                .returning(RepositoryDelivery.id)
                .execution_options(synchronize_session=False)
            )
        ).scalar_one_or_none()
    if row_id is not None:
        values: dict[str, Any] = {"last_delivery_at": now}
        if repository is not None:
            if await _id_is_taken(session, integration, repository.external_id):
                repository = replace(repository, external_id=None)
            values |= repository.values()
        await session.execute(
            update(RepositoryIntegration)
            .where(RepositoryIntegration.id == integration.id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
    return row_id


def queue_processing(deliveries: Iterable[int | tuple[int, int]]) -> int:
    """Queue ``process_repository_delivery`` for each row; never raises. Returns how many were queued.

    Each item is a row id (a new delivery, its first try) or ``(row id,
    attempt)`` as the sweeper claimed it. A row that could not be queued stays
    ``accepted`` and the sweeper queues it later.
    """
    from specivo.tasks.repositories import process_repository_delivery

    queued = 0
    for item in deliveries:
        delivery_id, attempt = item if isinstance(item, tuple) else (item, 0)
        try:
            process_repository_delivery.apply_async(args=[delivery_id, attempt], retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail the forge's request
            logger.warning(
                "Could not queue repository delivery %d (%s); the sweeper will retry it",
                delivery_id,
                type(exc).__name__,
            )
            continue
        queued += 1
    return queued
