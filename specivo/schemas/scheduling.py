"""Pydantic schemas for the scheduling cascade: preview and apply date changes along ``precedes`` relations.

Dates are plain calendar dates (``2026-12-08``), stored exactly as sent
whatever the caller's time zone, as for an issue's own ``start_date`` and
``due_date``. A plan names only issues the caller may see, and a preview
shows nothing that depends on the dates or status of the others: see
:class:`SchedulePlanOut`.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator

#: Most issues one request may change directly (as a bulk edit); the cascade itself is capped by the service.
MAX_CHANGES = 100

ScheduleMode = Literal["push", "shift"]


class ScheduleChangeIn(BaseModel):
    """One requested change: the issue and its new dates. An omitted (or null) date keeps the current one.

    ``lock_version``, when sent, is the issue's ``lock_version`` the caller's
    dates were based on: a preview or apply of an issue changed since then is
    refused with 409 ``conflict_lock_version`` (the timeline sends the one of
    the bar that was dragged).
    """

    issue: str = Field(min_length=1, max_length=64, description="Issue display key, e.g. ACME-12.")
    start_date: date | None = None
    due_date: date | None = None
    lock_version: int | None = Field(
        default=None, ge=0, le=2_147_483_647, description="Refuse (409) when the issue's lock_version differs."
    )

    @field_validator("due_date")
    @classmethod
    def _not_before_start(cls, value: date | None, info: ValidationInfo) -> date | None:
        start = info.data.get("start_date")
        if value is not None and start is not None and value < start:
            raise ValueError("due_date must not be before start_date")
        return value


class SchedulePreviewIn(BaseModel):
    """The changes to plan and the mode: ``push`` (followers move only when they would overlap) or ``shift``."""

    changes: list[ScheduleChangeIn] = Field(min_length=1, max_length=MAX_CHANGES)
    mode: ScheduleMode = "push"


class ScheduleApplyIn(SchedulePreviewIn):
    """The same changes and mode as the preview, with the ``plan_token`` it returned."""

    plan_token: str = Field(min_length=1, max_length=128)


class ScheduledMoveOut(BaseModel):
    """One issue's dates before and after, and why it moves.

    ``because`` is ``requested``, ``follows`` (``because_issue`` and its
    ``delay``) or ``parent``; ``because_issue`` is null when the caller may
    not see that issue.
    """

    issue: str
    subject: str
    old_start_date: date | None
    old_due_date: date | None
    start_date: date | None
    due_date: date | None
    delta_days: int
    because: str
    because_issue: str | None = None
    delay: int | None = None


class BlockedIssueOut(BaseModel):
    """A visible issue the cascade would move but the caller (or the person an agent works for) may not.

    ``reason``: ``not_permitted``, ``workflow_rule`` (``message`` holds the
    rule's text), ``on_behalf_of_not_permitted`` or ``on_behalf_of_inactive``.
    """

    issue: str
    subject: str
    reason: str
    message: str | None = None


class MaybeMoveOut(BaseModel):
    """A visible issue whose new dates depend on issues the caller may not see: it may move, dates not shown."""

    issue: str
    subject: str


class ScheduleConflictOut(BaseModel):
    """A ``precedes`` constraint the dates break: ``successor`` starts before ``earliest_start``."""

    predecessor: str
    successor: str
    delay: int | None
    earliest_start: date
    start_date: date


class SchedulePlanOut(BaseModel):
    """What a cascade does (preview) or did (apply).

    ``moves`` lists every issue that is (or was) written, the requested ones
    first. ``derived`` lists parents whose dates follow from their children
    (never written directly).

    A preview never depends on issues the caller may not see. A visible
    issue whose new dates depend on a hidden one is listed in ``may_move``
    instead, without dates, whether it would move or not.
    ``hidden_affected`` is true when an issue the caller may not see can be
    reached from the requested ones (it may or may not move; no count).
    ``applicable`` is false while a visible issue is ``blocked``; apply then
    answers 403 ``cascade_blocked``. Apply still refuses (403
    ``cascade_blocked``, ``details.hidden_blocked`` true) when a hidden issue
    would really have to move.
    """

    mode: ScheduleMode
    applied: bool
    applicable: bool
    moves: list[ScheduledMoveOut]
    derived: list[ScheduledMoveOut]
    blocked: list[BlockedIssueOut]
    may_move: list[MaybeMoveOut]
    hidden_affected: bool
    conflicts_remaining: list[ScheduleConflictOut]
    plan_token: str
