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

Reading needs only that the reader may open the meeting (the router checks);
users are named as the reader may see them ("Someone" otherwise). The text
fields of a row a redaction hid hold the placeholder, and only a reader
allowed to see redacted text gets the originals
(:func:`specivo.services.transcript_redaction.revision_texts`).
"""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import TRANSCRIPT_IMPORTED, TRANSCRIPT_VERIFIED, Meeting
from specivo.models.passage import PassageRevision
from specivo.models.user import User
from specivo.schemas.transcript_review import PassageRevisionOut, RevisionAction
from specivo.services import acting_principal, meeting_participants
from specivo.services.meeting_service import principal_details
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: Why a verified transcript stopped being so: taken back on request, or changed (edit or import).
REASON_REQUEST = "request"
REASON_EDITED = "edited"

_audit = SecurityAuditService()


def principal_columns(actor: User) -> dict[str, Any]:
    """The who-columns of a revision row by *actor*, from the call's acting principal."""
    principal = acting_principal.principal_for(actor.id)
    return {
        "user_id": actor.id,
        "api_key_id": principal.api_key_id if principal else None,
        "agent_session_id": principal.agent_session_id if principal else None,
        "on_behalf_of_id": principal.on_behalf_of_id if principal else None,
        "autonomous": principal.autonomous if principal else False,
    }


def record(
    session: AsyncSession,
    meeting: Meeting,
    actor: User,
    action: str,
    *,
    passage_number: int | None = None,
    numbers: list[int] | None = None,
    **values: Any,
) -> PassageRevision:
    """Add one revision row of *action* by *actor*; *values* are the old and new columns and ``details``.

    *numbers* (default: *passage_number*) go into ``details["numbers"]``.
    """
    details = dict(values.pop("details", None) or {})
    involved = numbers if numbers is not None else ([passage_number] if passage_number is not None else [])
    if involved:
        details["numbers"] = involved
    row = PassageRevision(
        meeting_id=meeting.id,
        passage_number=passage_number,
        action=action,
        details=details or None,
        **values,
        **principal_columns(actor),
    )
    session.add(row)
    return row


async def log_review_event(
    session: AsyncSession, meeting: Meeting, actor: User, event: AuditEvent, extra: dict[str, Any]
) -> None:
    """The audit row of a verify or unverify: the meeting number, *extra* and the principal; never any text."""
    details: dict[str, Any] = {"number": meeting.number, **extra}
    details.update(principal_details(actor))
    await _audit.log_event(
        session,
        event,
        user_id=actor.id,
        resource_type="meeting",
        resource_id=meeting.id,
        project_id=meeting.project_id,
        details=details,
    )


async def set_unverified(
    session: AsyncSession, meeting: Meeting, actor: User, reason: str, *, after: str | None = None
) -> None:
    """Make the transcript ``imported`` again with an ``unverify`` row and its audit event (*after*: the change)."""
    meeting.transcript_status = TRANSCRIPT_IMPORTED
    meeting.verified_by_id = None
    meeting.verified_at = None
    details: dict[str, Any] = {"reason": reason}
    if after is not None:
        details["after"] = after
    record(session, meeting, actor, "unverify", details=details)
    await log_review_event(session, meeting, actor, AuditEvent.MEETING_TRANSCRIPT_UNVERIFIED, details)


async def unverify_after_change(session: AsyncSession, meeting: Meeting, actor: User, action: str) -> None:
    """After any change to a verified transcript (edit, split, merge, delete, import): it is no longer verified."""
    if meeting.transcript_status == TRANSCRIPT_VERIFIED:
        await set_unverified(session, meeting, actor, REASON_EDITED, after=action)


class RevisionReader:
    """See the module docstring."""

    async def list_for_reader(
        self,
        session: AsyncSession,
        meeting: Meeting,
        reader: User,
        *,
        passage: int | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[PassageRevisionOut], int]:
        """A page of the meeting's revisions, oldest first, and how many there are; *passage* narrows to one number."""
        where = [PassageRevision.meeting_id == meeting.id]
        if passage is not None:
            where.append(
                or_(PassageRevision.passage_number == passage, PassageRevision.details["numbers"].contains([passage]))
            )
        total = int(await session.scalar(select(func.count(PassageRevision.id)).where(*where)) or 0)
        rows = list(
            (
                await session.execute(
                    select(PassageRevision).where(*where).order_by(PassageRevision.id).offset(offset).limit(limit)
                )
            ).scalars()
        )
        people = await meeting_participants.people_out(
            session, reader, {uid for r in rows for uid in (r.user_id, r.on_behalf_of_id) if uid is not None}
        )
        # Imported here: transcript_redaction writes its rows through this module.
        from specivo.services import transcript_redaction

        texts = await transcript_redaction.revision_texts(session, meeting, reader, rows)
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
                autonomous=r.autonomous,
                created_at=r.created_at,
            )
            for r in rows
        ], total
