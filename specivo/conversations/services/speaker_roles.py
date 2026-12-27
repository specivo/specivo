"""Whether a speaker of a chat is staff, a client or a bot: what the rules about requests ask.

- **bot**: the source says the account is one;
- **staff**: mapped, through a verified link or by hand, to an active user
  who is a member of the conversation's project;
- **client**: everybody else. An external participant is one, and so is a
  speaker mapped to nobody, whatever name they show: a stranger taken for
  staff would have their requests ignored.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports

if TYPE_CHECKING:
    from specivo.conversations.models.conversation import Conversation
    from specivo.conversations.models.passage import Speaker
    from specivo.conversations.schemas.chat_people import SpeakerRole


def speaker_role(speaker: Speaker, project_members: Collection[int]) -> SpeakerRole:
    """The role of *speaker*, given which users are members of the conversation's project."""
    if speaker.is_bot:
        return "bot"
    if speaker.user_id is not None and speaker.user_id in project_members:
        return "staff"
    return "client"


async def speaker_roles(
    session: AsyncSession, conversation: Conversation, speakers: Sequence[Speaker]
) -> dict[int, SpeakerRole]:
    """The role of each of *speakers* of *conversation*, by speaker id."""
    users = {s.user_id for s in speakers if s.user_id is not None}
    members = await ports.people().project_members(session, conversation.project_id, users)
    return {s.id: speaker_role(s, members) for s in speakers}
