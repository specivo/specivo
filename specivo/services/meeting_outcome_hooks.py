"""How glossary mentions follow a meeting's transcript, and decisions the meeting itself.

**Glossary mentions** made by rule name one passage by id only
(``source_passage_id``; the passages live in schema ``conv``, so there is no
foreign key) and are kept in step by the passage hooks of the conversations
facade, registered on import (:func:`install`, from ``conversation_ports``).
Each runs in the edit's transaction, under the owner's and the
conversation's row locks. No statement here names a ``conv`` table.

- **split** and **edit**: nothing here; the glossary rule runs again over
  the changed passages after the commit.
- **merge**: the second passage's mentions go (the rule runs again over the
  merged passage after the commit).
- **delete**, **replace import** (clear): the passages' mentions are deleted.
- **redact**: the passage's mentions are deleted at once (each keeps an
  excerpt of the text), and the rule makes them again from the new text
  after the commit.

None of them blocks a delete or a replace.

**Decisions and action items** point at excerpts, whose parts follow the
transcript themselves; when an excerpt goes with its passages, core clears
it as their source (``passage_link_hooks.excerpts_removed``): a decision keeps
its meeting, an action item stays on the meeting.

**Deleting the meeting** (:func:`forget_meeting`, from
``MeetingService.delete``): decisions keep their rows and lose the meeting
and excerpt source; action items and mentions go with the meeting by
cascade, and an issue made from an action item stays.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update

from specivo.conversations import api as conversations
from specivo.core.sql_ids import values_in
from specivo.models.concept import ConceptMention
from specivo.models.decision import Decision
from specivo.models.meeting import Meeting

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

_UNSYNCED: dict[str, Any] = {"synchronize_session": False}


async def _drop_mentions(session: AsyncSession, where: ColumnElement[bool]) -> None:
    await session.execute(delete(ConceptMention).where(where).execution_options(**_UNSYNCED))


class OutcomeHooks:
    """See the module docstring. The hooks protocol passes what some hooks need and these do not (``ARG002``)."""

    async def has_links(self, session: AsyncSession, passage_id: uuid.UUID) -> bool:  # noqa: ARG002
        return False

    async def on_split(
        self,
        session: AsyncSession,  # noqa: ARG002
        passage_id: uuid.UUID,  # noqa: ARG002
        new_passage_id: uuid.UUID,  # noqa: ARG002
        cut: int,  # noqa: ARG002
        second_offset: int,  # noqa: ARG002
    ) -> None:
        return None

    async def on_merge(self, session: AsyncSession, first_id: uuid.UUID, second_id: uuid.UUID, shift: int) -> None:  # noqa: ARG002
        await _drop_mentions(session, ConceptMention.source_passage_id == second_id)

    async def on_redact(self, session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:  # noqa: ARG002
        await _drop_mentions(session, ConceptMention.source_passage_id == passage_id)

    async def on_edit(self, session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:  # noqa: ARG002
        return None

    async def on_delete(self, session: AsyncSession, passage_ids: Sequence[uuid.UUID], actor: User) -> None:  # noqa: ARG002
        ids = list(passage_ids)
        if not ids:
            return
        await _drop_mentions(session, values_in(ConceptMention.source_passage_id, ids))

    async def on_clear(self, session: AsyncSession, conversation_id: int, actor: User) -> None:  # noqa: ARG002
        meeting_id = await session.scalar(select(Meeting.id).where(Meeting.conversation_id == conversation_id))
        if meeting_id is None:
            return
        await _drop_mentions(session, ConceptMention.source_meeting_id == meeting_id)


async def forget_meeting(session: AsyncSession, meeting_id: int) -> None:
    """Before a meeting is deleted: its decisions keep their rows and lose the meeting and excerpt source."""
    await session.execute(
        update(Decision)
        .where(Decision.source_meeting_id == meeting_id)
        .values(source_meeting_id=None, source_excerpt_id=None)
        .execution_options(**_UNSYNCED)
    )


_hooks = OutcomeHooks()


def install() -> None:
    """Register the hooks (idempotent); called on import."""
    conversations.register_link_hooks(_hooks)


install()
