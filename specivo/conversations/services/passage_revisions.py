"""The edit history of a transcript: one ``passage_revisions`` row per change, and its reading.

Every change writes a row (:func:`record`): an import, a text edit, a speaker
change, a split, a merge, a delete, verify and unverify. The row names who
made it (``user_id``), the API key and agent session it came through, the
person an agent acted for (``on_behalf_of_id``; a person's own key names that
person) or that it acted for nobody (``autonomous``), all taken from the
acting principal of the call. A browser session records only the user.

``details`` always holds ``numbers``, the passage numbers the change involved,
so the history of one passage (:meth:`RevisionReader.list_for_reader` with
``passage``) also finds the split that made it and the merge that ended it.

Rows are kept per conversation and read in ``seq`` order: their ids are UUID
v7 built from the time of the passage they concern as it was stored (the
time in the passage's own id, which a reschedule does not move), or the
conversation's base time when none, so a month of a kind keeps its history in
the same partitions as its passages, and the ids do not sort by when a change
was made. A redaction keeps every row it points at in its own month
(``transcript_redaction``).

Reading needs only that the reader may open the meeting (the router checks);
users are named only to a reader inside the project, and as the reader may
see them ("Someone" otherwise); a reader outside the project reads "a project
member" or "an agent" (``People.actors_out``). The text
fields of a row a redaction hid hold the placeholder, and only a reader
allowed to see redacted text gets the originals
(:func:`specivo.conversations.services.transcript_redaction.revision_texts`).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import PassageRevision
from specivo.conversations.policy import (
    EVENT_TRANSCRIPT_UNVERIFIED,
    TranscriptOwner,
    policy_for,
)
from specivo.conversations.schemas.transcript_review import PassageRevisionOut, RevisionAction

if TYPE_CHECKING:
    from specivo.models.user import User

#: Why a verified transcript stopped being so: taken back on request, or changed (edit or import).
REASON_REQUEST = "request"
REASON_EDITED = "edited"

#: Transcript statuses an owner keeps (a meeting's ``transcript_status``).
STATUS_NONE = "none"
STATUS_IMPORTED = "imported"
STATUS_VERIFIED = "verified"


def principal_columns(actor: User) -> dict[str, Any]:
    """The who-columns of a revision row by *actor*, from the call's acting principal."""
    principal = ports.access().principal(actor)
    return {
        "user_id": actor.id,
        "api_key_id": principal.api_key_id if principal else None,
        "agent_session_id": principal.agent_session_id if principal else None,
        "on_behalf_of_id": principal.on_behalf_of_id if principal else None,
        "autonomous": principal.autonomous if principal else False,
    }


def record(
    session: AsyncSession,
    conversation: Conversation,
    actor: User,
    action: str,
    *,
    at: datetime,
    passage_number: int | None = None,
    numbers: list[int] | None = None,
    **values: Any,
) -> PassageRevision:
    """Add one revision row of *action* by *actor*; *values* are the old and new columns and ``details``.

    *at* is the time the row belongs to (the time of the passage's id, or the
    conversation's base time), which gives its id and so its partition.
    *numbers* (default: *passage_number*) go into ``details["numbers"]``.
    """
    details = dict(values.pop("details", None) or {})
    involved = numbers if numbers is not None else ([passage_number] if passage_number is not None else [])
    if involved:
        details["numbers"] = involved
    row = PassageRevision(
        kind=conversation.kind,
        id=uuid7_at(at),
        conversation_id=conversation.id,
        passage_number=passage_number,
        action=action,
        details=details or None,
        **values,
        **principal_columns(actor),
    )
    session.add(row)
    return row


async def set_unverified(
    session: AsyncSession,
    conversation: Conversation,
    owner: TranscriptOwner,
    actor: User,
    reason: str,
    *,
    after: str | None = None,
) -> None:
    """Make the transcript ``imported`` again with an ``unverify`` row and its audit event (*after*: the change)."""
    policy = policy_for(conversation.kind)
    owner.transcript_status = STATUS_IMPORTED
    owner.verified_by_id = None
    owner.verified_at = None
    details: dict[str, Any] = {"reason": reason}
    if after is not None:
        details["after"] = after
    record(session, conversation, actor, "unverify", at=policy.base_time(owner), details=details)
    await policy.audit(session, owner, actor, EVENT_TRANSCRIPT_UNVERIFIED, details)


async def unverify_after_change(
    session: AsyncSession, conversation: Conversation, owner: TranscriptOwner, actor: User, action: str
) -> None:
    """After any change to a verified transcript (edit, split, merge, delete, import): it is no longer verified."""
    if owner.transcript_status == STATUS_VERIFIED:
        await set_unverified(session, conversation, owner, actor, REASON_EDITED, after=action)


async def transcript_changed_at(session: AsyncSession, kind: str, conversation_ids: set[int]) -> dict[int, datetime]:
    """When each transcript of *conversation_ids* last changed: its newest revision, by conversation id.

    Every change writes a revision (module docstring), so this moves on an
    edit, split, merge, delete, import, redaction or verification. One
    statement for any number of conversations; none for an empty set. A
    conversation without revisions is left out.
    """
    if not conversation_ids:
        return {}
    rows = await session.execute(
        select(PassageRevision.conversation_id, func.max(PassageRevision.created_at))
        .where(PassageRevision.kind == kind, PassageRevision.conversation_id.in_(sorted(conversation_ids)))
        .group_by(PassageRevision.conversation_id)
    )
    return {int(cid): at for cid, at in rows.all()}


class RevisionReader:
    """See the module docstring."""

    async def list_for_reader(
        self,
        session: AsyncSession,
        conversation: Conversation,
        reader: User,
        *,
        passage: int | None = None,
        offset: int = 0,
        limit: int = 50,
        newest_first: bool = False,
    ) -> tuple[list[PassageRevisionOut], int]:
        """A page of the conversation's revisions and how many; *passage* narrows to one number.

        Oldest first (the REST order), or the latest first with *newest_first* (the History tab's order),
        so a page of the latest changes is one offset query whichever page is asked for.
        """
        where = [PassageRevision.conversation_id == conversation.id]
        if passage is not None:
            where.append(
                or_(PassageRevision.passage_number == passage, PassageRevision.details["numbers"].contains([passage]))
            )
        total = int(await session.scalar(select(func.count()).where(*where)) or 0)
        order = PassageRevision.seq.desc() if newest_first else PassageRevision.seq
        rows = list(
            (
                await session.execute(select(PassageRevision).where(*where).order_by(order).offset(offset).limit(limit))
            ).scalars()
        )
        people = await ports.people().actors_out(
            session,
            reader,
            conversation.project_id,
            {uid for r in rows for uid in (r.user_id, r.on_behalf_of_id) if uid is not None},
        )
        # Imported here: transcript_redaction writes its rows through this module.
        from specivo.conversations.services import transcript_redaction

        texts = await transcript_redaction.revision_texts(session, conversation, reader, rows)
        return [
            PassageRevisionOut(
                id=r.id,
                action=cast("RevisionAction", r.action),
                passage_number=r.passage_number,
                old_text=texts[r.id].old_text,
                new_text=texts[r.id].new_text,
                old_speaker_id=r.old_speaker_id,
                new_speaker_id=r.new_speaker_id,
                details=texts[r.id].details,
                redacted=texts[r.id].redacted,
                user=people.get(r.user_id) if r.user_id is not None else None,
                on_behalf_of=people.get(r.on_behalf_of_id) if r.on_behalf_of_id is not None else None,
                via_api_key=r.api_key_id is not None,
                own_key=r.on_behalf_of_id is not None and r.on_behalf_of_id == r.user_id,
                autonomous=r.autonomous,
                created_at=r.created_at,
            )
            for r in rows
        ], total
