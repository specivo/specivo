"""Request and response schemas of transcript review: edit, split, merge, delete, verify, and the edit history."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator

from specivo.conversations.schemas.people import ParticipantUserOut, TranscriptStatus
from specivo.conversations.schemas.transcript import PassageOut
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS, TRANSCRIPT_MAX_SPEAKER_CHARS, TRANSCRIPT_MAX_TIME_MS

RevisionAction = Literal[
    "edit_text", "change_speaker", "split", "merge", "delete", "import", "verify", "unverify", "redact", "unredact"
]


class PassageEditIn(BaseModel):
    """``PATCH /{n}/passages/{number}/``: new text, another speaker, or both.

    The speaker is named by ``speaker_id`` (a speaker of this meeting; ``null``
    for none) or by ``speaker`` (a label: the meeting's speaker of that label,
    or a new unmapped one), not both.
    """

    lock_version: int = Field(description="The passage's lock_version as read; 409 when it changed since")
    text: str | None = Field(default=None, min_length=1, max_length=TRANSCRIPT_MAX_PASSAGE_CHARS)
    speaker_id: int | None = Field(default=None, gt=0)
    speaker: str | None = Field(default=None, max_length=TRANSCRIPT_MAX_SPEAKER_CHARS)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("The text cannot be blank")
        return value.strip() if value is not None else None

    @field_validator("speaker")
    @classmethod
    def _speaker(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("The speaker label cannot be blank")
        return value.strip() if value is not None else None

    @model_validator(mode="after")
    def _one_change(self) -> PassageEditIn:
        if "speaker_id" in self.model_fields_set and self.speaker is not None:
            raise ValueError("Give speaker_id or speaker, not both")
        if self.text is None and not self.changes_speaker:
            raise ValueError("Give text, speaker_id or speaker")
        return self

    @property
    def changes_speaker(self) -> bool:
        return "speaker_id" in self.model_fields_set or self.speaker is not None


class PassageSplitIn(BaseModel):
    """``POST /{n}/passages/{number}/split/``: cut the text at ``at`` (code points); optionally where the time is cut.

    Without ``at_ms`` the times are divided in proportion to the text.
    """

    at: int = Field(gt=0, le=TRANSCRIPT_MAX_PASSAGE_CHARS, description="A code point offset into the text")
    at_ms: int | None = Field(default=None, ge=0, le=TRANSCRIPT_MAX_TIME_MS)
    lock_version: int | None = Field(default=None, description="When given, 409 if the passage changed since")


class PassageMergeIn(BaseModel):
    """``POST /{n}/passages/{number}/merge/``: merge the passage with the next one."""

    force: bool = Field(default=False, description="Merge passages of different speakers (the first one's is kept)")
    lock_version: int | None = Field(default=None, description="When given, 409 if the passage changed since")


class PassageRedactIn(BaseModel):
    """``POST /{n}/passages/{number}/redact/``: hide a span of the passage's text, or all of it.

    ``start`` and ``end`` count code points (as ``at`` of a split) and are
    widened to whole characters; without both the whole passage is hidden. A
    number that is no passage any more (deleted, merged away) hides its
    history only and takes no span.
    """

    start: int | None = Field(default=None, ge=0, le=TRANSCRIPT_MAX_PASSAGE_CHARS)
    end: int | None = Field(default=None, gt=0, le=TRANSCRIPT_MAX_PASSAGE_CHARS)
    lock_version: int | None = Field(
        default=None, description="Required with a span; when given, 409 if the passage changed since"
    )

    @model_validator(mode="after")
    def _span(self) -> PassageRedactIn:
        if (self.start is None) != (self.end is None):
            raise ValueError("Give both start and end, or neither for the whole passage")
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("end must be after start")
        if self.start is not None and self.lock_version is None:
            raise ValueError("A span needs the passage's lock_version: offsets go stale when the text changes")
        return self

    @property
    def whole(self) -> bool:
        return self.start is None


class PassageRedactionPurgeIn(BaseModel):
    """``POST /{n}/redactions/{id}/purge/``: delete what a redaction hid, for good; ``confirm`` must be true."""

    confirm: StrictBool = Field(
        default=False, description="Must be true: the hidden text is deleted for everyone and cannot be restored"
    )


class PassageRedactionUndoIn(BaseModel):
    """``POST /{n}/redactions/{id}/undo/``: show what a redaction hid to all readers again; ``confirm`` must be true."""

    confirm: StrictBool = Field(
        default=False, description="Must be true: every reader of the meeting sees the hidden text again"
    )


class PassageRedactionUndoOut(BaseModel):
    """The result of undoing a redaction. Holds no transcript text: the restored text is read as usual.

    ``span_placed`` says whether the hidden words went back into the passage:
    true when they did, false when the passage no longer holds the
    redaction's ``[redacted]`` mark where it was (it was edited, split,
    merged or deleted since, or a later redaction covers the mark), null for
    a redaction of a passage's history only. ``unplaced`` then says where the
    words went, on the ``unredact`` row of the history: ``shown`` to every
    reader, ``hidden`` while another redaction of the passage still hides it
    (administrators read them; undoing that redaction shows them), or
    ``purged`` (that redaction was purged, so they are not kept).
    """

    redaction_id: uuid.UUID
    passage_number: int
    revision_id: uuid.UUID = Field(description="The ``unredact`` row of the history")
    restored_revisions: int = Field(description="How many history rows show their text again")
    kept_revisions: int = Field(description="How many history rows another redaction still hides")
    span_placed: bool | None = Field(description="The hidden words went back into the passage; null: none to place")
    unplaced: Literal["shown", "hidden", "purged"] | None = Field(
        default=None, description="Where words that were not placed went (on the unredact row of the history)"
    )
    transcript_status: TranscriptStatus
    meeting_lock_version: int


class HiddenAttachment(BaseModel):
    position: int
    filename: str | None
    text: str | None


class PassageRedactionOut(BaseModel):
    """One redaction. ``start``, ``end``, ``text`` and ``attachments`` (what was hidden) only for a reader allowed
    to see it.

    After a purge (``purged_at``, ``purged_by``) nobody sees them: they are gone.
    """

    id: uuid.UUID
    passage_number: int
    revision_id: uuid.UUID
    whole: bool = Field(description="The whole passage was hidden")
    history_only: bool = Field(description="A passage no longer in the transcript: only its history was hidden")
    hidden_revisions: int = Field(description="How many earlier history rows it hid")
    user: ParticipantUserOut | None
    created_at: datetime
    start: int | None = None
    end: int | None = None
    text: str | None = None
    attachments: list[HiddenAttachment] | None = Field(
        default=None, description="The names and texts hidden of a chat message's attachments"
    )
    reason: str | None = Field(default=None, description="source_deleted: the message was deleted in the chat")
    imported: bool = Field(
        default=False, description="The message is known only from an export file; the chat itself has not confirmed it"
    )
    purged_at: datetime | None = Field(default=None, description="When the hidden text was deleted for good")
    purged_by: ParticipantUserOut | None = None


class TranscriptChangeOut(BaseModel):
    """The result of an edit, split or merge: the passages as they are now, and the transcript's status."""

    passages: list[PassageOut] = Field(description="The changed and new passages, in reading order")
    removed_numbers: list[int] = Field(default_factory=list)
    transcript_status: TranscriptStatus
    meeting_lock_version: int = Field(description="The meeting's lock_version now (an unverify moves it)")


class TranscriptVerificationOut(BaseModel):
    """The transcript's review status after verify or unverify."""

    transcript_status: TranscriptStatus
    verified_by: ParticipantUserOut | None = None
    verified_at: datetime | None = None
    meeting_lock_version: int


class PassageRevisionOut(BaseModel):
    """One change to a meeting's transcript, oldest first.

    ``user`` made it, through an API key when ``via_api_key``; ``on_behalf_of``
    is the person an agent acted for (a person's own key names that person,
    ``own_key``); both are named only to a reader inside the project who may
    list them, others read a role or "Someone" without an id;
    ``autonomous`` an agent that acts for nobody. ``details`` holds the numbers
    involved (``numbers``) and what else the action changed: for a split the
    new number and the second part's text, for a merge the merged number and
    its text, for a speaker change the labels. ``replaced_import``: the source
    sent a message that only an export file had; what the file said is not kept.

    ``redacted`` marks a row whose text a later redaction hid: its text
    fields then hold ``[redacted]``, except for a reader allowed to see
    redacted text (a signed-in global or project administrator).
    """

    id: uuid.UUID = Field(
        description=(
            "A UUID v7; the list is in the order of the changes, not of the ids. The id can change when a "
            "redaction hides the row (it moves into the redaction's month); its place in the list stays."
        )
    )
    action: RevisionAction
    passage_number: int | None
    old_text: str | None
    new_text: str | None
    old_speaker_id: int | None
    new_speaker_id: int | None
    details: dict[str, Any] | None
    user: ParticipantUserOut | None
    on_behalf_of: ParticipantUserOut | None
    via_api_key: bool
    own_key: bool = Field(
        default=False,
        description="Made through the person's own API key: on_behalf_of is the same person as user, not an agent's.",
    )
    autonomous: bool
    created_at: datetime
    redacted: bool = False
