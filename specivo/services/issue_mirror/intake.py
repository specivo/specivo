"""Which ``issues`` and ``issue_comment`` deliveries the hook endpoint stores.

An ``issues`` event is stored ``accepted`` only while the integration mirrors
issues and the action is one the mirror handles (:data:`MIRRORED_ACTIONS`),
and only when its payload has an issue's shape. Everything else is ``ignored``
with no payload, and spends nothing of the integration's rate limit. A new
issue spends that limit; a change to an issue spends one of its own
(:func:`mirror_budget`), so an outsider editing an issue over and over never
crowds out pushes and new issues. Comments spend others again: their text
one, their deletion another, so no flood of comments keeps a deletion out.
This reads only the integration already loaded and the payload: no query.

A new comment is also ``ignored`` while the mirror's ``comments`` switch is
off; edits and deletions of comments copied before still count.

The backlog limit (at most :data:`~specivo.core.constants.ISSUE_MIRROR_BACKLOG_MAX`
waiting deliveries) is enforced by the worker when a delivery has to wait for
the hourly window (:func:`specivo.services.issue_mirror.budget.wait_or_drop`),
so the endpoint stays as cheap as for a push.
"""

from __future__ import annotations

from typing import Any

from specivo.hooks.development import KIND_ISSUE_COMMENT
from specivo.hooks.providers import ForgeProvider
from specivo.models.repository import DELIVERY_ACCEPTED, DELIVERY_IGNORED, RepositoryIntegration
from specivo.services.issue_mirror.settings import comments_enabled, mirroring_enabled
from specivo.services.repository_delivery_retry import REASON_COMMENTS_OFF, REASON_MIRRORING_OFF

ACTION_OPENED = "opened"
ACTION_EDITED = "edited"
ACTION_CLOSED = "closed"
ACTION_REOPENED = "reopened"
ACTION_TRANSFERRED = "transferred"
ACTION_DELETED = "deleted"
#: The actions about one field the rules may read (:mod:`.mapping`), with that field.
FIELD_ACTIONS = {
    "labeled": "labels",
    "unlabeled": "labels",
    "typed": "type",
    "untyped": "type",
    "milestoned": "milestone",
    "demilestoned": "milestone",
    "assigned": "assignees",
    "unassigned": "assignees",
    "field_added": "priority",
    "field_removed": "priority",
}
#: Those of them that take the value they name away.
REMOVING_ACTIONS = frozenset({"unlabeled", "untyped", "demilestoned", "unassigned"})
#: The actions that say nothing about the state: it is only what the issue had at the time.
STATELESS_ACTIONS = frozenset({ACTION_EDITED, *FIELD_ACTIONS})
#: The ``issues`` actions the mirror handles.
MIRRORED_ACTIONS = frozenset(
    {ACTION_OPENED, ACTION_EDITED, ACTION_CLOSED, ACTION_REOPENED, ACTION_TRANSFERRED, ACTION_DELETED, *FIELD_ACTIONS}
)

ACTION_CREATED = "created"
#: The ``issue_comment`` actions the mirror handles.
MIRRORED_COMMENT_ACTIONS = frozenset({ACTION_CREATED, ACTION_EDITED, ACTION_DELETED})

#: Rate limit buckets of the hook endpoint, per integration: every used delivery, changes to issues
#: and their deletion (edits over and over must not keep one out), the text of comments, and their deletion.
BUDGET_DELIVERIES = "git_hook"
BUDGET_ISSUE_CHANGES = "git_hook_issue_changes"
BUDGET_ISSUE_DELETIONS = "git_hook_issue_deletions"
BUDGET_COMMENTS = "git_hook_issue_comments"
BUDGET_COMMENT_DELETIONS = "git_hook_issue_comment_deletions"
#: Everything signed with the replay key, stored or not, so it never spends what the forge's own deliveries need.
BUDGET_REPLAY = "git_hook_issue_replay"

REASON_ACTION_NOT_MIRRORED = "action_not_mirrored"
REASON_NOT_AN_ISSUE = "not_an_issue"
REASON_NOT_AN_ISSUE_COMMENT = "not_an_issue_comment"
#: The delivery is about another repository than the integration's (it changed while the delivery waited).
REASON_OTHER_REPOSITORY = "other_repository"


def mirror_budget(kind: str | None, payload: dict[str, Any]) -> str:
    """The rate limit bucket an accepted delivery of the event kind *kind* (``MIRROR_KINDS``) spends."""
    if kind == KIND_ISSUE_COMMENT:
        return BUDGET_COMMENT_DELETIONS if payload.get("action") == ACTION_DELETED else BUDGET_COMMENTS
    if payload.get("action") == ACTION_DELETED:
        return BUDGET_ISSUE_DELETIONS
    return BUDGET_DELIVERIES if payload.get("action") == ACTION_OPENED else BUDGET_ISSUE_CHANGES


def classify_mirror_event(
    kind: str | None, provider: ForgeProvider, integration: RepositoryIntegration, payload: dict[str, Any]
) -> tuple[str, str | None, str | None]:
    """``(status, detail, reason)`` of a verified delivery of the event kind *kind* for the connected repository."""
    if not mirroring_enabled(integration):
        return DELIVERY_IGNORED, "Issue mirroring is off for this repository; nothing was stored.", REASON_MIRRORING_OFF
    if kind == KIND_ISSUE_COMMENT:
        return _classify_comment(provider, integration, payload)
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


def _classify_comment(
    provider: ForgeProvider, integration: RepositoryIntegration, payload: dict[str, Any]
) -> tuple[str, str | None, str | None]:
    event = provider.parse_issue_comment(payload)
    if event is None:
        return (
            DELIVERY_IGNORED,
            "The payload does not describe a comment on an issue; nothing was stored.",
            REASON_NOT_AN_ISSUE_COMMENT,
        )
    if event.action not in MIRRORED_COMMENT_ACTIONS:
        return (
            DELIVERY_IGNORED,
            f"Comment action {event.action} is not mirrored; nothing was stored.",
            REASON_ACTION_NOT_MIRRORED,
        )
    if event.action == ACTION_CREATED and not comments_enabled(integration):
        return DELIVERY_IGNORED, "Comments of this repository are not copied; nothing was stored.", REASON_COMMENTS_OFF
    return DELIVERY_ACCEPTED, None, None
