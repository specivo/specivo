"""Which ``issues`` deliveries the hook endpoint stores.

An ``issues`` event is stored ``accepted`` only while the integration mirrors
issues and the action is one the mirror handles (:data:`MIRRORED_ACTIONS`),
and only when its payload has an issue's shape. Everything else is ``ignored``
with no payload, and spends nothing of the integration's rate limit. A new
issue spends that limit; a change to an issue spends one of its own
(:func:`issue_budget`), so an outsider editing an issue over and over never
crowds out pushes and new issues. This reads only the integration already
loaded and the payload: no query.

The backlog limit (at most :data:`~specivo.core.constants.ISSUE_MIRROR_BACKLOG_MAX`
waiting deliveries) is enforced by the worker when a delivery has to wait for
the hourly window (:func:`specivo.services.issue_mirror.processing.backlog_full`),
so the endpoint stays as cheap as for a push.
"""

from __future__ import annotations

from typing import Any

from specivo.hooks.providers import ForgeProvider
from specivo.models.repository import DELIVERY_ACCEPTED, DELIVERY_IGNORED, RepositoryIntegration
from specivo.services.issue_mirror.settings import mirroring_enabled
from specivo.services.repository_delivery_retry import REASON_MIRRORING_OFF

ACTION_OPENED = "opened"
ACTION_EDITED = "edited"
ACTION_CLOSED = "closed"
ACTION_REOPENED = "reopened"
ACTION_TRANSFERRED = "transferred"
ACTION_DELETED = "deleted"
#: The ``issues`` actions the mirror handles.
MIRRORED_ACTIONS = frozenset(
    {ACTION_OPENED, ACTION_EDITED, ACTION_CLOSED, ACTION_REOPENED, ACTION_TRANSFERRED, ACTION_DELETED}
)

#: Rate limit buckets of the hook endpoint, per integration: every used delivery, and changes to issues.
BUDGET_DELIVERIES = "git_hook"
BUDGET_ISSUE_CHANGES = "git_hook_issue_changes"

REASON_ACTION_NOT_MIRRORED = "action_not_mirrored"
REASON_NOT_AN_ISSUE = "not_an_issue"
#: The delivery is about another repository than the integration's (it changed while the delivery waited).
REASON_OTHER_REPOSITORY = "other_repository"


def issue_budget(payload: dict[str, Any]) -> str:
    """The rate limit bucket an accepted ``issues`` delivery spends."""
    return BUDGET_DELIVERIES if payload.get("action") == ACTION_OPENED else BUDGET_ISSUE_CHANGES


def classify_issue_event(
    provider: ForgeProvider, integration: RepositoryIntegration, payload: dict[str, Any]
) -> tuple[str, str | None, str | None]:
    """``(status, detail, reason)`` of a verified ``issues`` delivery for the connected repository."""
    if not mirroring_enabled(integration):
        return DELIVERY_IGNORED, "Issue mirroring is off for this repository; nothing was stored.", REASON_MIRRORING_OFF
    event = provider.parse_issue(payload)
    if event is None:
        return DELIVERY_IGNORED, "The payload does not describe an issue; nothing was stored.", REASON_NOT_AN_ISSUE
    if event.action not in MIRRORED_ACTIONS:
        return (
            DELIVERY_IGNORED,
            f"Issue action {event.action} is not mirrored; nothing was stored.",
            REASON_ACTION_NOT_MIRRORED,
        )
    return DELIVERY_ACCEPTED, None, None
