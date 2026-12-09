"""Request and response schemas of meeting action items."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.conversations.schemas.people import ParticipantUserOut
from specivo.models.meeting_action_item import TEXT_MAX
from specivo.schemas.excerpt import ExcerptPartOut, SelectionIn

ActionItemStatus = Literal["open", "done", "dropped"]
#: ``open`` and ``done`` as an item reads: an item whose issue is closed reads as done.
ActionItemState = Literal["open", "done", "dropped"]


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    clean = value.strip()
    if not clean:
        raise ValueError("The text must not be empty")
    return clean


class ActionItemCreate(SelectionIn):
    """``POST /{n}/action-items/``: an action item of the meeting, from a selection of its passages or for all of it.

    The selection is an ``excerpt_id`` of the meeting or ``parts``
    (``specivo.schemas.excerpt``); neither: an item of the whole meeting. The
    assignee is a user (``assignee_id``) or an external participant of the
    meeting (``assignee_external_id``), at most one.
    """

    optional_selection: ClassVar[bool] = True

    text: str = Field(min_length=1, max_length=TEXT_MAX)
    assignee_id: int | None = Field(default=None, gt=0)
    assignee_external_id: int | None = Field(default=None, gt=0)
    due_date: date | None = None

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str) -> str | None:
        return _text(value)

    @model_validator(mode="after")
    def _one_assignee(self) -> ActionItemCreate:
        if self.assignee_id is not None and self.assignee_external_id is not None:
            raise ValueError("Give assignee_id or assignee_external_id, not both")
        return self


class ActionItemUpdate(BaseModel):
    """``PATCH /{n}/action-items/{id}/``: only the fields sent change; ``null`` clears the assignee and the due day."""

    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(default=None, min_length=1, max_length=TEXT_MAX)
    assignee_id: int | None = Field(default=None, gt=0)
    assignee_external_id: int | None = Field(default=None, gt=0)
    due_date: date | None = None
    status: ActionItemStatus | None = None

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str | None) -> str | None:
        return _text(value)

    @model_validator(mode="after")
    def _shape(self) -> ActionItemUpdate:
        for name in ("text", "status"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        if self.assignee_id is not None and self.assignee_external_id is not None:
            raise ValueError("Give assignee_id or assignee_external_id, not both")
        return self


class ActionItemIssueCreate(BaseModel):
    """``POST /{n}/action-items/{id}/issue/``: an issue in the meeting's project from the item.

    The subject defaults to the item's text, the assignee and due day are the item's.
    """

    model_config = ConfigDict(extra="forbid")

    tracker_id: int = Field(gt=0)
    subject: str | None = Field(default=None, min_length=1, max_length=1024)
    priority_id: int | None = Field(default=None, gt=0)


class ActionItemAssigneeOut(BaseModel):
    """Who the item is for: a user (``Someone`` for one the reader may not list) or an external participant."""

    user: ParticipantUserOut | None = None
    external_id: int | None = None
    external_name: str | None = None


class ActionItemIssueOut(BaseModel):
    """The issue made from an item, when the reader may see it."""

    ref: str
    subject: str
    url: str
    status: str
    closed: bool


class ActionItemOut(BaseModel):
    """An action item as one reader may see it.

    ``status`` is what was set (``open``, ``done``, ``dropped``); ``state`` is
    how it reads: ``done`` also for an open item whose issue is closed.
    ``issue`` is null when there is none or the reader may not see it
    (``has_issue`` says which). ``excerpt_id`` and ``parts`` are the
    passages it was taken from, ``passage_number`` the first of them; all
    null for an item of the whole meeting or whose passages are gone.
    """

    id: int
    meeting_ref: str
    meeting_title: str
    text: str
    status: ActionItemStatus
    state: ActionItemState
    assignee: ActionItemAssigneeOut | None = None
    due_date: date | None = None
    passage_number: int | None = None
    excerpt_id: int | None = None
    parts: list[ExcerptPartOut] | None = None
    has_issue: bool
    issue: ActionItemIssueOut | None = None
    provenance: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class ActionItemIssueResult(BaseModel):
    """The issue made from an action item, and the item with it."""

    issue_ref: str
    issue_id: int
    url: str
    item: ActionItemOut
