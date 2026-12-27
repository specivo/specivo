"""A meeting's conversation: the meeting policy of the passage services, and keeping the two in step.

A meeting keeps its row in the core schema (schedule, roster, visibility,
media, transcript status); its transcript (passages, speakers, history,
redactions) lives in its conversation in schema ``conv``
(``meetings.conversation_id``, created with the meeting, number = the
meeting's number). No foreign key joins the two, so this module does what a
cascade would: it creates the conversation with the meeting, mirrors who may
open a restricted meeting into ``conversation_members`` and deletes the
conversation with the meeting.

:class:`MeetingPolicy` is what the passage services of
:mod:`specivo.conversations` ask whenever something depends on the meeting:

- before a write: the "on behalf of" guard, the meeting's row lock with its
  visibility checked again under it, then the conversation's row lock
  (``meeting_access.recheck_under_lock``); an import runs the whole
  ``transcript_access.recheck`` instead, after its parse;
- the time of a passage: the meeting's start plus ``start_ms``;
- audit events ``meeting_transcript_*`` and ``meeting_speaker_mapped``
  (resource ``meeting``, its number, never text), and ``meeting.updated``
  for its readers; a refused attempt (``meeting_transcript_import_refused``)
  goes through ``audit_throttle`` (one row a minute per actor, key, meeting
  and code), outside the transaction its refusal rolls back;
- the transcript status on the meeting row (:class:`~specivo.conversations.policy.TranscriptOwner`);
- the roster for speaker matching, adding a mapped speaker as a participant,
  and pruning external people a restricted meeting no longer names.

Access mirror (:func:`sync_access`): ``conversations.access`` is ``members``
for a restricted meeting (``participants``), else ``project``; the members
(origin ``meeting_roster``) are the meeting's user participants and its
author (``owner``), for both visibilities. It runs in the same transaction as
every change of the roster, the visibility or the author. A deleted user,
API key, agent session or external participant leaves no member row and no
id behind in ``conv``: the delete listeners of
:mod:`specivo.services.conversation_references` (imported here) clear them in
the same transaction, and the nightly orphan sweep clears what a raw SQL
delete leaves.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.constants import TRANSCRIPT_MAX_MEETING_PASSAGES
from specivo.core.sql_ids import id_in
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, VISIBILITY_PROJECT, Meeting, MeetingParticipant
from specivo.models.meeting_series import MeetingSeries
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import (
    audit_throttle,
    conversation_references,  # noqa: F401  (registers the delete listeners)
    domain_events,
)
from specivo.services.meeting_access import guard, lock_meeting, meeting_not_found, person_sees, recheck_under_lock
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request

_audit = SecurityAuditService()
#: The throttle of refused attempts (``audit_refusal``): one row a minute per key, kept per process without Valkey.
_REFUSAL_POLICY = audit_throttle.Policy(local_fallback=True)

_EVENTS: dict[str, AuditEvent] = {
    conversations.EVENT_TRANSCRIPT_IMPORTED: AuditEvent.MEETING_TRANSCRIPT_IMPORTED,
    conversations.EVENT_TRANSCRIPT_IMPORT_REFUSED: AuditEvent.MEETING_TRANSCRIPT_IMPORT_REFUSED,
    conversations.EVENT_TRANSCRIPT_VERIFIED: AuditEvent.MEETING_TRANSCRIPT_VERIFIED,
    conversations.EVENT_TRANSCRIPT_UNVERIFIED: AuditEvent.MEETING_TRANSCRIPT_UNVERIFIED,
    conversations.EVENT_TRANSCRIPT_REDACTED: AuditEvent.MEETING_TRANSCRIPT_REDACTED,
    conversations.EVENT_TRANSCRIPT_REDACTION_PURGED: AuditEvent.MEETING_TRANSCRIPT_REDACTION_PURGED,
    conversations.EVENT_TRANSCRIPT_REDACTION_UNDONE: AuditEvent.MEETING_TRANSCRIPT_REDACTION_UNDONE,
    conversations.EVENT_SPEAKER_MAPPED: AuditEvent.MEETING_SPEAKER_MAPPED,
}


#: The conversation's access for each meeting visibility.
_ACCESS: dict[str, str] = {
    VISIBILITY_PARTICIPANTS: conversations.ACCESS_MEMBERS,
    VISIBILITY_PROJECT: conversations.ACCESS_PROJECT,
}


def _meeting(owner: conversations.TranscriptOwner) -> Meeting:
    return cast("Meeting", owner)


async def conversation_of(session: AsyncSession, meeting: Meeting) -> conversations.Conversation:
    """The meeting's conversation (404 when it is gone)."""
    return await conversations.get(session, meeting.conversation_id)


async def expected_access(session: AsyncSession, meeting: Meeting) -> conversations.ExpectedAccess:
    """Who may open *meeting*, as its conversation should say; see the module docstring."""
    roles: dict[int, str] = {
        uid: conversations.ROLE_MEMBER
        for uid in await session.scalars(
            select(MeetingParticipant.user_id).where(
                MeetingParticipant.meeting_id == meeting.id, MeetingParticipant.user_id.is_not(None)
            )
        )
        if uid is not None
    }
    if meeting.author_id is not None:
        roles[meeting.author_id] = conversations.ROLE_OWNER
    access = _ACCESS[meeting.visibility]  # a visibility added later must say its access here (KeyError until then)
    return conversations.ExpectedAccess(access=access, origin=conversations.ORIGIN_MEETING_ROSTER, roles=roles)


async def sync_access(session: AsyncSession, meeting: Meeting) -> None:
    """Mirror who may open *meeting* into its conversation; see the module docstring."""
    expected = await expected_access(session, meeting)
    await conversations.replace_members(
        session, meeting.conversation_id, access=expected.access, origin=expected.origin, roles=expected.roles
    )


async def delete_transcript(session: AsyncSession, conversation_id: int) -> None:
    """Delete a meeting's transcript: its passage links and quote copies (core), then its conversation and ``conv``.

    The caller holds the meeting's row lock; the conversation's is taken here, before the links go, so a
    rule run that holds it finishes first and leaves no link behind.
    """
    from specivo.services import quote_copies

    await conversations.lock(session, await conversations.get(session, conversation_id))
    await session.execute(
        delete(PassageLink)
        .where(PassageLink.conversation_id == conversation_id)
        .execution_options(synchronize_session=False)
    )
    await quote_copies.delete_for_conversations(session, [conversation_id])
    await conversations.delete_conversation(session, conversation_id)


async def delete_project_transcripts(session: AsyncSession, project_id: int) -> None:
    """Before a project is deleted: lock its series and meetings, then delete their passage links and conversations.

    The series first (``FOR NO KEY UPDATE``, as ``meeting_series_access.lock_series``), then the meetings: the
    order of ``materialise`` and of a speaker mapping, so the project's cascade to its series waits for neither.
    """
    await session.execute(
        select(MeetingSeries.id)
        .where(MeetingSeries.project_id == project_id)
        .order_by(MeetingSeries.id)
        .with_for_update(key_share=True)
    )
    await session.execute(
        select(Meeting.id).where(Meeting.project_id == project_id).order_by(Meeting.id).with_for_update()
    )
    from specivo.services import quote_copies

    ids = await conversations.lock_project(session, project_id)
    if ids:
        await session.execute(
            delete(PassageLink)
            .where(id_in(PassageLink.conversation_id, ids))
            .execution_options(synchronize_session=False)
        )
        # Issues of other projects may hold copies of these meetings' words; with the transcripts gone, so are they.
        await quote_copies.delete_for_conversations(session, ids)
    # A chat has no core row a foreign key guards: its writer locks the project (``ProjectAccess.lock_project``).
    # Locked here too, last, a chat created meanwhile is either committed and purged below, or refused.
    await session.execute(select(Project.id).where(Project.id == project_id).with_for_update())
    await conversations.purge_project(session, project_id)


class MeetingPolicy:
    """The ``meeting`` policy; see the module docstring."""

    kind = conversations.KIND_MEETING
    passage_cap: int | None = TRANSCRIPT_MAX_MEETING_PASSAGES
    import_text_origin = "transcription"
    reviewable = True
    reads_by_time = False

    async def owner(self, session: AsyncSession, conversation: conversations.Conversation) -> Meeting:
        meeting = await session.scalar(select(Meeting).where(Meeting.conversation_id == conversation.id))
        if meeting is None:
            raise meeting_not_found()
        return meeting

    async def lock_owner(self, session: AsyncSession, conversation: conversations.Conversation) -> Meeting:
        meeting = await self.owner(session, conversation)
        await lock_meeting(session, meeting)
        return meeting

    async def begin_write(
        self, session: AsyncSession, conversation: conversations.Conversation, actor: User
    ) -> Meeting:
        meeting = await self.owner(session, conversation)
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        await conversations.lock(session, conversation)
        return meeting

    async def begin_import(
        self,
        session: AsyncSession,
        conversation: conversations.Conversation,
        actor: User,
        request: Request | None,
    ) -> Meeting:
        from specivo.services import transcript_access  # it imports the meeting service, which imports this module

        meeting = await self.owner(session, conversation)
        await lock_meeting(session, meeting)  # 404 when the meeting was deleted meanwhile
        meeting = await transcript_access.recheck(session, meeting.project_id, meeting.number, actor, request)
        await conversations.lock(session, conversation)
        return meeting

    async def confirm_after_write(
        self, session: AsyncSession, owner: conversations.TranscriptOwner, actor: User
    ) -> None:
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, _meeting(owner))

    def passage_time(self, owner: conversations.TranscriptOwner, start_ms: int | None) -> datetime:
        starts_at = _meeting(owner).starts_at
        return starts_at if start_ms is None else starts_at + timedelta(milliseconds=start_ms)

    def base_time(self, owner: conversations.TranscriptOwner) -> datetime:
        return _meeting(owner).starts_at

    async def audit(
        self,
        session: AsyncSession,
        owner: conversations.TranscriptOwner,
        actor: User,
        event: str,
        details: dict[str, Any],
    ) -> None:
        from specivo.services.meeting_service import principal_details

        meeting = _meeting(owner)
        payload: dict[str, Any] = {"number": meeting.number, **details}
        payload.update(principal_details(actor))
        await _audit.log_event(
            session,
            _EVENTS[event],
            user_id=actor.id,
            resource_type="meeting",
            resource_id=meeting.id,
            project_id=meeting.project_id,
            details=payload,
        )

    async def audit_refusal(
        self,
        session: AsyncSession,
        owner: conversations.TranscriptOwner,
        actor: User,
        event: str,
        details: dict[str, Any],
    ) -> None:
        from specivo.services import acting_principal
        from specivo.services.meeting_service import principal_details

        meeting = _meeting(owner)
        principal = acting_principal.principal_for(actor.id)
        key_id = principal.api_key_id if principal is not None else None
        audit_event = _EVENTS[event]
        payload: dict[str, Any] = {"number": meeting.number, "api_key_id": key_id, **details}
        payload.update(principal_details(actor))
        await audit_throttle.write(
            session,
            f"{audit_event}:{meeting.id}:{actor.id}:{key_id or '-'}:{details.get('code', '-')}",
            audit_event,
            # Anyone who manages meetings can repeat it at will: throttled in this process while Valkey is down.
            policy=_REFUSAL_POLICY,
            user_id=actor.id,
            resource_type="meeting",
            resource_id=meeting.id,
            project_id=meeting.project_id,
            details=payload,
        )

    async def announce(
        self, session: AsyncSession, owner: conversations.TranscriptOwner, actor: User, fields: list[str]
    ) -> None:
        await domain_events.transcript_reviewed(session, _meeting(owner), actor, fields)

    async def announce_import(self, session: AsyncSession, owner: conversations.TranscriptOwner, actor: User) -> None:
        await domain_events.transcript_imported(session, _meeting(owner), actor)

    async def announce_speakers(self, session: AsyncSession, owner: conversations.TranscriptOwner, actor: User) -> None:
        await domain_events.speakers_mapped(session, _meeting(owner), actor)

    def roster_user_clause(
        self, owner: conversations.TranscriptOwner, user_id: ColumnElement[Any]
    ) -> ColumnElement[bool]:
        return exists(
            select(MeetingParticipant.id).where(
                MeetingParticipant.meeting_id == owner.id, MeetingParticipant.user_id == user_id
            )
        )

    def roster_external_clause(
        self, owner: conversations.TranscriptOwner, external_participant_id: Any
    ) -> ColumnElement[bool]:
        return exists(
            select(MeetingParticipant.id).where(
                MeetingParticipant.meeting_id == owner.id,
                MeetingParticipant.external_participant_id == external_participant_id,
            )
        )

    async def add_to_roster(
        self, session: AsyncSession, owner: conversations.TranscriptOwner, key: conversations.PersonKey, actor: User
    ) -> bool:
        from specivo.services.meeting_service import MeetingService

        return await MeetingService().add_participant(session, _meeting(owner), key, actor)

    async def prune_external_people(
        self, session: AsyncSession, owner: conversations.TranscriptOwner, ids: Sequence[int]
    ) -> None:
        meeting = _meeting(owner)
        if ids and meeting.visibility == VISIBILITY_PARTICIPANTS:
            from specivo.services.external_participant_service import ExternalParticipantService

            await ExternalParticipantService().prune_orphans(session, meeting.project_id, list(ids))

    async def expected_access(
        self, session: AsyncSession, conversation: conversations.Conversation
    ) -> conversations.ExpectedAccess | None:
        meeting = await session.scalar(
            select(Meeting).where(Meeting.conversation_id == conversation.id).execution_options(populate_existing=True)
        )
        return await expected_access(session, meeting) if meeting is not None else None


conversations.register_policy(MeetingPolicy())
