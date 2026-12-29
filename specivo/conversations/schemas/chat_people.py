"""The people of a chat, and whose the accounts of a source are."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictStr

from specivo.conversations.schemas.ingest import ExternalId
from specivo.conversations.schemas.people import ExternalParticipantOut, ParticipantUserOut
from specivo.conversations.schemas.source import UserId
from specivo.conversations.schemas.speaker import PersonIn, SpeakerOut

SpeakerRole = Literal["staff", "client", "bot"]


class ChatPersonIn(PersonIn):
    """``PATCH .../chat/{n}/people/{id}/``: who the speaker is.

    Give at most one of ``user_id``, ``user_login``, ``external_participant_id``
    and ``external_name``; none of them maps the speaker to nobody. It never
    lets anybody into the chat.
    """


class SuggestionOut(BaseModel):
    """Somebody whose name or login is the speaker's name: a hint, not a proof. One of the two is set."""

    user: ParticipantUserOut | None = None
    external: ExternalParticipantOut | None = None


class ChatPersonOut(SpeakerOut):
    """One speaker of a chat.

    ``label`` is the name the source sent last, and anybody can choose such a
    name; the account behind it is what counts.
    """

    username: str | None = Field(description="The login at the source, as sent last")
    external_user_id: str | None = Field(description="The account's id at the source; null without the manage right")
    role: SpeakerRole = Field(description="staff: mapped to a member of the project; client: everybody else")
    verified: bool = Field(description="Whether the mapped user proved that the account is theirs")
    is_bot: bool
    do_not_record: bool | None = Field(
        description="Whether what the account sends is left out on its owner's wish; null without the manage right"
    )
    last_passage_number: int | None
    imported: bool = Field(
        description="Whether all their messages are known only from an export file: the chat itself has not confirmed "
        "that this account wrote"
    )
    ended_at: datetime | None = Field(
        description="When the account was linked or unlinked: its later messages belong to another entry of the list"
    )
    joined_at: datetime | None
    left_at: datetime | None
    suggestions: list[SuggestionOut] = Field(
        description="For a speaker nobody mapped yet, to a reader with the manage right"
    )


class LinkCodeOut(BaseModel):
    """A new code, shown this once."""

    code: str = Field(description="Send it to the bot from your chat account. Works once")
    expires_at: datetime


class AccountLinkIn(BaseModel):
    """``POST /conversation-sources/{id}/links/``: an account sent the bot a link code."""

    model_config = ConfigDict(extra="forbid")

    external_user_id: ExternalId
    link_code: StrictStr = Field(min_length=1, max_length=64)
    display_name: StrictStr | None = Field(default=None, max_length=1000)
    username: StrictStr | None = Field(default=None, max_length=1000)


class AccountLinkedOut(BaseModel):
    """The account is linked. Of the user the bot is told the display name and nothing else."""

    external_user_id: str
    user_display_name: str = Field(
        description="Whose account it is now. Repeat it in the private chat where the code was sent"
    )
    verified_at: AwareDatetime


class LinkCodeCheckedOut(BaseModel):
    """``POST /conversation-sources/{id}/links/check/``: the code is good and still unused."""

    user_display_name: str = Field(
        description="Whose account it would become. Ask the sender in the private chat to confirm before linking"
    )


class AccountLinkSet(BaseModel):
    """``PUT /conversation-sources/{id}/links/{external_user_id}/`` by an administrator."""

    model_config = ConfigDict(extra="forbid")

    user_id: UserId


class AccountSourceOut(BaseModel):
    id: int
    kind: str
    name: str


class ChatAccountOut(BaseModel):
    """One of the caller's own linked accounts."""

    id: int
    source: AccountSourceOut
    external_user_id: str
    display_name: str | None
    username: str | None
    verified_at: datetime


class SourceAccountOut(BaseModel):
    """A linked account of a source, for administrators."""

    external_user_id: str
    display_name: str | None
    username: str | None
    user: ParticipantUserOut
    verified_at: datetime


class RecordingPreferenceIn(BaseModel):
    """Whether what an account sends is stored."""

    model_config = ConfigDict(extra="forbid")

    do_not_record: StrictBool = Field(description="True: nothing the account sends from now on is stored")


class RecordingPreferenceOut(BaseModel):
    external_user_id: str
    do_not_record: bool = Field(
        description="What holds now: the account of an erased person stays unrecorded whatever the bot asks for"
    )
