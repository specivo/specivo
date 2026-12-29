"""Erasing a person's data from chats and meetings: the request, its preview and its report.

Only the preview names people, to the administrator who has to recognise
them; nothing of it is stored. The report holds ids, refs and counts.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from specivo.conversations.schemas.ingest import ExternalId

ErasureStatus = Literal["preview", "running", "done", "failed"]
_BigId = Annotated[int, Field(gt=0, le=9_223_372_036_854_775_807)]
_Id = Annotated[int, Field(gt=0, le=2_147_483_647)]
#: Accounts, and external participants, of one person.
MAX_PICKED = 50
#: A fingerprint has a few characters for each chat of the person.
MAX_FINGERPRINT = 1_000_000


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErasureAccountIn(_In):
    """An account of a chat source, by the id the source gives it."""

    source_id: _BigId
    external_user_id: ExternalId


class ErasureRequestCreate(_In):
    """Who to erase: every account and external participant that is this one person."""

    accounts: list[ErasureAccountIn] = Field(default_factory=list, max_length=MAX_PICKED)
    external_participant_ids: list[_Id] = Field(default_factory=list, max_length=MAX_PICKED)
    block: StrictBool = Field(
        default=False, description="Store nothing the accounts send after the erasure either, for good"
    )

    @model_validator(mode="after")
    def _somebody(self) -> Self:
        if not self.accounts and not self.external_participant_ids:
            raise ValueError("Name at least one account or external participant")
        return self


class ErasureConfirmIn(_In):
    phrase: str = Field(max_length=100, description="The preview's confirm_phrase, typed")
    fingerprint: str = Field(
        max_length=MAX_FINGERPRINT,
        description="The preview's fingerprint. When the erasure would be another one by now, the answer is 409 "
        "preview_changed, with a new preview in details.preview",
    )


class ErasureAccountOut(BaseModel):
    source_id: int
    external_user_id: str
    display_name: str | None
    username: str | None
    do_not_record: bool


class ErasureParticipantOut(BaseModel):
    id: int
    project_key: str | None
    name: str


class ErasureConversationRef(BaseModel):
    project_key: str | None
    kind: str
    number: int


class ErasurePreviewConversation(ErasureConversationRef):
    passages: int = Field(description="Messages or transcript passages whose text will be erased")
    unmapped_speakers: int = Field(
        description="Speakers of a meeting nobody mapped. If one is the person, map it before you confirm: "
        "what it said is not erased otherwise"
    )
    merged_in: int = Field(
        description="Passages of somebody else that were merged into the person's: those words are erased with them"
    )
    given_away: int = Field(
        description="Passages that were the person's until somebody gave them to another speaker. They are not erased: "
        "give back what is the person's before you confirm"
    )
    replaced_history: int = Field(
        description="Entries in the change history of a transcript that a new import replaced. Nobody can say any more "
        "who said these words, so the text of all of them is erased"
    )
    legal_hold: bool = Field(description="The erasure is refused until the hold is cleared")


class ErasurePreviewOut(BaseModel):
    """What the erasure would change; of one that failed, what is left to erase."""

    id: int
    status: ErasureStatus
    expires_at: datetime = Field(description="Ask for a new preview after this time")
    confirm_phrase: str = Field(description="Send this as `phrase` to confirm")
    fingerprint: str = Field(description="Send this as `fingerprint` to confirm: it names what this preview found")
    block: bool
    accounts: list[ErasureAccountOut]
    external_participants: list[ErasureParticipantOut]
    conversation_count: int
    passage_count: int
    conversations: list[ErasurePreviewConversation] = Field(description="At most 500 of them")
    connected_accounts: list[ErasureAccountOut] = Field(
        description="Accounts mapped to the picked participants that are NOT part of this request"
    )
    connected_participants: list[ErasureParticipantOut] = Field(
        description="External participants the picked accounts are mapped to that are NOT part of this request"
    )
    kept_speakers: int = Field(
        description="Speakers of the picked accounts that stay: they are mapped to a user or to somebody not picked"
    )


class ErasureCopyOut(BaseModel):
    """An issue, a decision or a meeting's own text that may repeat the person's words."""

    kind: Literal["issue", "decision", "meeting"]
    id: int
    ref: str | None = Field(description="As shown in Specivo; null when it was deleted since")
    outcome: Literal["replaced", "check"] = Field(
        description="replaced: it quoted the person, the quote was replaced and nothing of the quoted "
        "messages was found in the rest; check: read it yourself, something may be left"
    )


class ErasureReportConversation(ErasureConversationRef):
    finished: bool
    counts: dict[str, int] = Field(
        description="passages, reactions, speakers; merged_in: passages of somebody else that went with them; "
        "unmapped_speakers: speakers of the meeting nobody mapped, whose words stayed; replaced_history: entries of "
        "the history of a replaced transcript that lost their text; title_check: the chat's title still has the name"
    )
    copies: list[ErasureCopyOut]
    merged_into: list[int] = Field(
        description="Passages of other people that hold words of the person since a merge; not changed"
    )
    given_away: list[int] = Field(
        description="Passages somebody gave from the person to another speaker before; not changed"
    )
    has_recording: bool = Field(description="A recording may hold the person's voice; it was not changed")


class ErasureReportOut(BaseModel):
    id: int
    status: ErasureStatus
    error: str | None = Field(description="Why it failed: a code or the class of an error")
    block: bool
    created_at: datetime
    confirmed_at: datetime | None
    finished_at: datetime | None
    counts: dict[str, int] = Field(
        description="Totals; kept_speakers, connected_accounts and connected_participants: what belongs with the "
        "person as far as Specivo knows and was not erased"
    )
    conversations: list[ErasureReportConversation]
