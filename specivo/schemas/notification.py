"""Pydantic schemas for notifications and notification preferences.

The item is built from a rendered view (:mod:`specivo.services.notification_render`),
never from a row: titles, labels and names are read and translated when the
item is served, under the reader's current permissions.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

# Kept equal to the constants in ``specivo.models.notification`` (a unit test checks).
Kind = Literal[
    "mention",
    "assignment",
    "new_issue",
    "comment",
    "status_change",
    "issue_change",
    "meeting",
    "conversation",
    "system",
]
Reason = Literal[
    "mentioned",
    "assigned",
    "mirrored",
    "reply",
    "author",
    "watching",
    "participant",
    "request_escalated",
    "request_overdue",
    "request_assigned",
    "administrator",
]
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
    """What the notification is about: an issue, a meeting (``ref`` ``meeting:ACME/12``), a chat
    (``conversation``, ``chat:ACME/7``; no page yet, so an empty ``url``), a recurring pattern,
    or an administration page (``admin``, an incoming mail alert)."""

    type: Literal["issue", "meeting", "conversation", "recurring_pattern", "admin"] = "issue"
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
# Preferences: one document per user
# ---------------------------------------------------------------------------

AgentActivity = Literal["all", "important", "none"]
#: Most projects one ``PUT`` may name.
MAX_PREFERENCE_PROJECTS = 100
#: ``email_delay_minutes`` range.
MAX_EMAIL_DELAY_MINUTES = 60


class ChannelsDoc(BaseModel):
    """The two channels of one category. Both are required; anything else is refused (422)."""

    model_config = ConfigDict(extra="forbid")

    in_app: StrictBool
    email: StrictBool


CategoryChannels = dict[Category, ChannelsDoc]


def _direct_in_app_kept(categories: CategoryChannels | None, where: str) -> None:
    direct = (categories or {}).get("direct")
    if direct is not None and not direct.in_app:
        raise ValueError(f"{where}: mentions and assignments always reach the inbox (direct.in_app must be true)")


class NotificationPreferencesOut(BaseModel):
    """The effective preferences of the caller.

    ``categories`` are the global choices with the built-in defaults filled
    in. ``projects`` maps a project key to the categories that project
    overrides (only those; the rest follow ``categories``).
    """

    categories: CategoryChannels
    projects: dict[str, CategoryChannels]
    agent_activity: AgentActivity
    email_delay_minutes: int
    live_announcements: bool


class NotificationPreferencesIn(BaseModel):
    """``PUT`` body: the same shape as the answer, every key optional.

    A key left out is not changed. ``categories`` sets the global choice of
    each category given. A project entry replaces that project's overrides
    with exactly the categories given; ``null`` (or ``{}``) removes them.
    """

    model_config = ConfigDict(extra="forbid")

    categories: CategoryChannels | None = None
    projects: dict[Annotated[str, Field(min_length=1, max_length=50)], CategoryChannels | None] | None = Field(
        default=None, max_length=MAX_PREFERENCE_PROJECTS
    )
    agent_activity: AgentActivity | None = None
    email_delay_minutes: StrictInt | None = Field(default=None, ge=0, le=MAX_EMAIL_DELAY_MINUTES)
    live_announcements: StrictBool | None = None

    @model_validator(mode="after")
    def _direct_stays_in_the_inbox(self) -> NotificationPreferencesIn:
        _direct_in_app_kept(self.categories, "categories")
        for key, categories in (self.projects or {}).items():
            _direct_in_app_kept(categories, f"projects.{key}")
        return self

    def touches_global(self) -> bool:
        """Whether the body changes anything outside the projects (refused to a project-limited key)."""
        return any(
            value is not None
            for value in (self.categories, self.agent_activity, self.email_delay_minutes, self.live_announcements)
        )
