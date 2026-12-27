"""What is remembered of a speaker from before: one hook, a memory for each kind of conversation.

The meeting series remembers who a label was in its earlier meetings (core);
a project remembers who an account of a chat was
(:mod:`~specivo.conversations.services.identity_memory`). A memory answers
only for the conversations it knows, and the caller checks that the person it
names may be used now.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Speaker
from specivo.conversations.ports import PersonKey

#: The person each of the unmapped speakers was before, by speaker id.
Memory = Callable[[AsyncSession, Conversation, Sequence[Speaker]], Awaitable[dict[int, PersonKey]]]
_memories: list[Memory] = []


def register_memory(memory: Memory) -> None:
    if memory not in _memories:
        _memories.append(memory)


def unregister_memory(memory: Memory) -> None:
    """Remove one added with :func:`register_memory` (tests)."""
    if memory in _memories:
        _memories.remove(memory)


async def recall(
    session: AsyncSession, conversation: Conversation, speakers: Sequence[Speaker]
) -> dict[int, PersonKey]:
    """What the memories say of *speakers*; the first that names a speaker wins."""
    ids = {s.id for s in speakers}
    found: dict[int, PersonKey] = {}
    for memory in _memories:
        for speaker_id, key in (await memory(session, conversation, speakers)).items():
            if speaker_id in ids:
                found.setdefault(speaker_id, key)
    return found
