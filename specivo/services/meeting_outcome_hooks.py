"""How decisions, action items and glossary mentions follow a meeting's transcript and the meeting itself.

They name a passage by id only (``source_passage_id``; the passages live in
schema ``conv``, so there is no foreign key) and are kept in step by the
passage hooks of the conversations facade, registered on import
(:func:`install`, from ``conversation_ports``). Each runs in the edit's
transaction, under the owner's and the conversation's row locks. No
statement here names a ``conv`` table.

- **split**: nothing moves; the outcome stays on the first part (it is not
  tied to words), and the glossary rule runs again over both parts after the
  commit.
- **merge**: decisions and action items of the second passage move to the
  first; its glossary mentions go (the rule runs again over the merged
  passage after the commit).
- **delete**: a decision keeps its meeting as its source and loses the
  passage; an action item stays on the meeting without a passage; the
  passage's glossary mentions are deleted.
- **replace import** (clear): the same for every passage of the transcript.
- **redact**: the passage's glossary mentions are deleted at once (each
  keeps an excerpt of the text), and the rule makes them again from the new
  text after the commit.
- **edit**: nothing here; the rule runs again over the passage after the commit.

None of them blocks a delete or a replace: an outcome is not tied to words.

**Deleting the meeting** (:func:`forget_meeting`, from
``MeetingService.delete``): decisions keep their rows and lose the meeting
and passage source; action items and mentions go with the meeting by
cascade, and an issue made from an action item stays.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update

from specivo.conversations import api as conversations
from specivo.models.concept import ConceptMention
from specivo.models.decision import Decision
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

_UNSYNCED: dict[str, Any] = {"synchronize_session": False}


async def _clear_passage_sources(session: AsyncSession, where_decision: Any, where_item: Any) -> None:
    await session.execute(
        update(Decision).where(where_decision).values(source_passage_id=None).execution_options(**_UNSYNCED)
    )
    await session.execute(
        update(MeetingActionItem).where(where_item).values(source_passage_id=None).execution_options(**_UNSYNCED)
    )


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
        await session.execute(
            update(Decision)
            .where(Decision.source_passage_id == second_id)
            .values(source_passage_id=first_id)
            .execution_options(**_UNSYNCED)
        )
        await session.execute(
            update(MeetingActionItem)
            .where(MeetingActionItem.source_passage_id == second_id)
            .values(source_passage_id=first_id)
            .execution_options(**_UNSYNCED)
        )
        await _drop_mentions(session, ConceptMention.source_passage_id == second_id)

    async def on_redact(self, session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:  # noqa: ARG002
        await _drop_mentions(session, ConceptMention.source_passage_id == passage_id)

    async def on_edit(self, session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:  # noqa: ARG002
        return None

    async def on_delete(self, session: AsyncSession, passage_ids: Sequence[uuid.UUID], actor: User) -> None:  # noqa: ARG002
        ids = list(passage_ids)
        if not ids:
            return
        await _clear_passage_sources(
            session, Decision.source_passage_id.in_(ids), MeetingActionItem.source_passage_id.in_(ids)
        )
        await _drop_mentions(session, ConceptMention.source_passage_id.in_(ids))

    async def on_clear(self, session: AsyncSession, conversation_id: int, actor: User) -> None:  # noqa: ARG002
        meeting_id = await session.scalar(select(Meeting.id).where(Meeting.conversation_id == conversation_id))
        if meeting_id is None:
            return
        await _clear_passage_sources(
            session,
            (Decision.source_meeting_id == meeting_id) & Decision.source_passage_id.is_not(None),
            (MeetingActionItem.meeting_id == meeting_id) & MeetingActionItem.source_passage_id.is_not(None),
        )
        await _drop_mentions(session, ConceptMention.source_meeting_id == meeting_id)


async def forget_meeting(session: AsyncSession, meeting_id: int) -> None:
    """Before a meeting is deleted: its decisions keep their rows and lose the meeting and passage source."""
    await session.execute(
        update(Decision)
        .where(Decision.source_meeting_id == meeting_id)
        .values(source_meeting_id=None, source_passage_id=None)
        .execution_options(**_UNSYNCED)
    )


_hooks = OutcomeHooks()


def install() -> None:
    """Register the hooks (idempotent); called on import."""
    conversations.register_link_hooks(_hooks)


install()
