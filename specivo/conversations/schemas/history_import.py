"""Importing a chat's older history from an export file: what a file holds, and how far an import is."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class HistoryImportOut(BaseModel):
    """One import of a chat's older history."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    state: Literal["queued", "running", "done", "failed", "cancelled"] = Field(
        description="cancelled: a person was erased meanwhile, whose messages the file may have held"
    )
    entries: int = Field(description="Entries of the file, also those that are no messages")
    position: int = Field(description="How many of them are dealt with")
    counts: dict[str, int] = Field(
        description=(
            "Messages by what became of them: stored, duplicate (stored before), before_notice, "
            "too_old_for_retention, not_recorded (their sender is not recorded), deleted (here or in the chat), "
            "invalid; and skipped: entries that are no messages"
        )
    )
    first_at: datetime | None = Field(description="The oldest message of the file")
    last_at: datetime | None = Field(description="The newest message of the file")
    error: str | None = Field(description="Why it ended early, a code; while it is running, why the last try failed")
    created_at: datetime
    finished_at: datetime | None


class HistoryFileError(BaseModel):
    """What is wrong with a file and where; never a value from it."""

    code: str
    path: str | None = Field(description="The place in the file, such as messages[12].id")
    message: str


class HistoryPersonOut(BaseModel):
    name: str | None = Field(description="The name in the file; null for an account that is deleted")
    messages: int


class HistoryMessageOut(BaseModel):
    """A message of the file, with its text as it would be stored."""

    sent_at: datetime
    sender: str | None
    text: str
    is_reply: bool
    edited: bool
    attachments: list[str] = Field(description="The kinds of the attached files")


class HistoryPreviewOut(BaseModel):
    """What an import of the file would do now. Nothing is stored."""

    ok: bool = Field(description="Whether the file can be imported into this chat")
    error: HistoryFileError | None = None
    messages: int = 0
    skipped: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Entries left out: service, unsupported, no_text (such as a poll), "
            "rich_text (laid out in blocks, without a plain text), no_sender, "
            "before_supergroup (written before the group became a supergroup)"
        ),
    )
    first_at: datetime | None = None
    last_at: datetime | None = None
    already_stored: int = 0
    stored_from: datetime | None = Field(
        default=None, description="What was written before is not stored: the recording notice, or the retention"
    )
    too_early: int = Field(default=0, description="Messages written before stored_from, and not stored yet")
    people_count: int = 0
    people: list[HistoryPersonOut] = Field(default_factory=list, description="Who wrote most, at most 200 of them")
    sample: list[HistoryMessageOut] = Field(
        default_factory=list, description="The file's first 20 messages, also those that would not be stored"
    )
