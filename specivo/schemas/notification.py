"""Pydantic schemas for notifications and notification preferences.

The item is built from a rendered view (:mod:`specivo.services.notification_render`),
never from a row: titles, labels and names are read and translated when the
item is served, under the reader's current permissions.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Kept equal to the constants in ``specivo.models.notification`` (a unit test checks).
Kind = Literal["mention", "assignment", "comment", "status_change", "issue_change", "system"]
Reason = Literal["mentioned", "assigned", "reply", "author", "watching"]
Category = Literal["direct", "comments", "changes", "system"]
State = Literal["inbox", "unread", "done", "all"]
Action = Literal["read", "unread", "done", "undone"]

#: Most ids one bulk call may name.
MAX_BULK_IDS = 500
#: Notification ids are BIGINT; anything outside ``1..MAX_NOTIFICATION_ID`` names no row.
MAX_NOTIFICATION_ID = 2**63 - 1
#: A notification id in a request body, refused (422) outside the column's range.
NotificationIdIn = Annotated[int, Field(ge=1, le=MAX_NOTIFICATION_ID)]


class _FromView(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class NotificationProjectOut(_FromView):
    key: str
    name: str


class NotificationSubjectOut(_FromView):
    """What the notification is about; today always an issue."""

    type: Literal["issue"] = "issue"
    ref: str
    title: str
    url: str


class NotificationActorOut(_FromView):
    """One actor; ``id`` and the name are left out ("Someone") for a user the reader may not list."""

    id: int | None
    name: str
    is_agent: bool = False


class NotificationChangeOut(_FromView):
    """One changed field, with its label and the old and new values named for the reader."""

    field: str
    label: str
    old: str | None = None
    new: str | None = None


class NotificationOut(_FromView):
    """One notification as the reader sees it now.

    When ``accessible`` is false the reader can no longer see the issue:
    ``project``, ``subject`` and ``excerpt`` are null, ``actors`` and
    ``changes`` are empty and ``title`` is the generic sentence.
    """

    id: int
    kind: Kind
    reason: Reason
    read_at: datetime | None
    done_at: datetime | None
    created_at: datetime
    last_event_at: datetime
    event_count: int
    accessible: bool
    project: NotificationProjectOut | None = None
    subject: NotificationSubjectOut | None = None
    actors: list[NotificationActorOut] = Field(default_factory=list)
    actor_count: int = 0
    title: str
    changes: list[NotificationChangeOut] = Field(default_factory=list)
    excerpt: str | None = None


class NotificationListOut(BaseModel):
    """One page of notifications, newest first."""

    items: list[NotificationOut]
    next_cursor: str | None = None
    unread_count: int


class NotificationCountsOut(BaseModel):
    """Unread notifications in total and per kind."""

    total: int
    by_kind: dict[str, int]


class NotificationStateIn(BaseModel):
    """``PATCH`` body: ``done: true`` implies read."""

    read: bool | None = None
    done: bool | None = None

    @model_validator(mode="after")
    def _something(self) -> NotificationStateIn:
        if self.read is None and self.done is None:
            raise ValueError("Give read and/or done")
        return self


class NotificationFilterIn(BaseModel):
    """The list's filters, for a bulk change."""

    state: State = "inbox"
    kind: list[Kind] = Field(default_factory=list)
    project_key: str | None = Field(default=None, max_length=50)
    issue_ref: str | None = Field(default=None, max_length=80)


class NotificationBulkIn(BaseModel):
    """A bulk state change: on the rows ``ids`` or, instead, on the rows ``filter`` selects."""

    action: Action
    ids: list[NotificationIdIn] | None = Field(default=None, max_length=MAX_BULK_IDS)
    filter: NotificationFilterIn | None = None

    @model_validator(mode="after")
    def _one_target(self) -> NotificationBulkIn:
        if (self.ids is None) == (self.filter is None):
            raise ValueError("Give either ids or filter")
        return self


class NotificationBulkOut(BaseModel):
    updated: int
    unread_count: int


# ---------------------------------------------------------------------------
# Preferences (one row per user, project and category)
# ---------------------------------------------------------------------------


class NotificationPreferenceUpdate(BaseModel):
    """Payload for creating or updating one category's channels, globally or for one project."""

    category: Category
    in_app: bool = True
    email: bool = True
    project_id: int | None = None


class NotificationPreferenceOut(BaseModel):
    """Response schema for a notification preference."""

    id: int
    user_id: int
    project_id: int | None
    category: Category
    in_app: bool
    email: bool
    created_at: datetime
    updated_at: datetime
