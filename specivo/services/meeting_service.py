"""Meetings: create with numbering, read for a reader, list, update, delete, participants.

The router checks the module and the permission (``meeting_access``); the
service does the rest of every write in one place for REST and, later, MCP
and the web pages:

- **Numbering**: ``projects.meeting_sequence`` is incremented atomically
  (``UPDATE ... RETURNING``), so concurrent creates get distinct numbers and
  a number is never reused after a delete.
- **Reading**: :meth:`MeetingService.get_for_reader` and
  :meth:`MeetingService.list_for_reader` go through
  ``meeting_visibility.visible_meetings_clause``; a meeting the reader may
  not open is 404 and is left out of lists and their counts.
- **Times**: stored in UTC with the zone they were planned in; a value
  without an offset is local time in that zone.
- **Writes** run the "on behalf of" guard (``meeting_access.guard``), record
  an audit event (number, visibility and field names; never the title) and
  emit the domain event (notifications to participants, live events to the
  readers).
- **Updates** need the current ``lock_version`` (409 otherwise), and take the
  row lock first, so two editors cannot both pass the check.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from specivo.conversations import api as conversations
from specivo.core.exceptions import ConflictError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import recipient_timezone
from specivo.models.meeting import TRANSCRIPT_NONE, VISIBILITY_PARTICIPANTS, Meeting, MeetingParticipant
from specivo.models.project import Project
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.schemas.meeting import (
    MeetingCreate,
    MeetingOut,
    MeetingStatus,
    MeetingUpdate,
    MeetingVisibility,
    ParticipantIn,
    TranscriptStatus,
)
from specivo.services import acting_principal, domain_events, meeting_participants, nameable_users
from specivo.services.entity_link_types import meeting_ref
from specivo.services.external_participant_service import ExternalParticipantService
from specivo.services.meeting_access import (
    audit_hidden_write,
    guard,
    meeting_not_found,
    person_sees,
    recheck_under_lock,
)
from specivo.services.meeting_conversation import delete_transcript, sync_access
from specivo.services.meeting_media_probe import rejection
from specivo.services.meeting_media_store import media_out, project_media_bytes, remove_media_file
from specivo.services.meeting_outcome_hooks import forget_meeting
from specivo.services.meeting_visibility import reader_ids, visible_meetings_clause
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: Fields a ``PATCH`` may change, in the order history and events name them.
UPDATABLE = (
    "title",
    "starts_at",
    "ends_at",
    "timezone",
    "location",
    "visibility",
    "status",
    "fixed_version_id",
    "sprint_id",
    "agenda",
    "notes",
    "media_url",
    "media_offset_ms",
)

_audit = SecurityAuditService()
_externals = ExternalParticipantService()


@dataclass(frozen=True, slots=True)
class MeetingFilters:
    """The filters of a meeting list; ``date_from`` / ``date_to`` are instants or the reader's local days."""

    date_from: datetime | date | None = None
    date_to: datetime | date | None = None
    status: str | None = None
    participant_id: int | None = None
    series_id: int | None = None
    #: True: only meetings with a transcript; False: only those without one.
    has_transcript: bool | None = None
    ascending: bool = False


@dataclass(frozen=True, slots=True)
class Occurrence:
    """What makes a new meeting the occurrence of a series: the series, the occurrence, its people (resolved)."""

    series_id: int
    occurrence_at: datetime
    participants: tuple[meeting_participants.Wanted, ...]


def to_utc(value: datetime, zone: str) -> datetime:
    """*value* as an aware UTC instant; a value without an offset is local time in *zone*."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo(zone))
    return value.astimezone(UTC)


def _day_start(day: date, zone: str) -> datetime:
    return datetime.combine(day, time.min, tzinfo=recipient_timezone(zone)).astimezone(UTC)


def date_bounds(
    date_from: datetime | date | None, date_to: datetime | date | None, reader: User
) -> tuple[datetime | None, datetime | None]:
    """``[start, end)`` of a date filter (:func:`parse_when`) in *reader*'s time zone.

    A day counts from its local midnight to the next one (inclusive day).
    """
    zone = reader.timezone or "UTC"
    start = end = None
    if isinstance(date_from, datetime):
        start = to_utc(date_from, zone)
    elif isinstance(date_from, date):
        start = _day_start(date_from, zone)
    if isinstance(date_to, datetime):
        end = to_utc(date_to, zone) + timedelta(microseconds=1)
    elif isinstance(date_to, date):
        end = _day_start(date_to + timedelta(days=1), zone)
    return start, end


def parse_when(value: str | None, field: str) -> datetime | date | None:
    """A list filter's bound: a day (``2026-12-03``) or an instant (ISO 8601, with or without an offset).

    Blank is None; anything else is 422 on *field*. A day counts in the reader's
    time zone (:class:`MeetingFilters`).
    """
    if value is None or not value.strip():
        return None
    value = value.strip()
    try:
        return date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(_("Give a date (YYYY-MM-DD) or a date and time (ISO 8601)"), field=field) from exc


def _filter_clauses(filters: MeetingFilters, reader: User) -> list[ColumnElement[bool]]:
    """The WHERE clauses of *filters* other than the participant one (dates in the reader's zone)."""
    start, end = date_bounds(filters.date_from, filters.date_to, reader)
    clauses: list[ColumnElement[bool]] = []
    if start is not None:
        clauses.append(Meeting.starts_at >= start)
    if end is not None:
        clauses.append(Meeting.starts_at < end)
    if filters.status is not None:
        clauses.append(Meeting.status == filters.status)
    if filters.series_id is not None:
        clauses.append(Meeting.series_id == filters.series_id)
    if filters.has_transcript is not None:
        has = Meeting.transcript_status != TRANSCRIPT_NONE
        clauses.append(has if filters.has_transcript else ~has)
    return clauses


def _check_times(starts_at: datetime, ends_at: datetime | None) -> None:
    if ends_at is not None and ends_at < starts_at:
        raise ValidationError(_("The end must not be before the start"), field="ends_at")


def principal_details(actor: User) -> dict[str, Any]:
    """What an audit row of a write through an API key says about the principal: on whose behalf, or autonomous."""
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        return {}
    if principal.acts_for_someone_else:
        return {"on_behalf_of": principal.on_behalf_of_id}
    if principal.autonomous:
        return {"autonomous": True}
    return {}


async def _may_list_user(session: AsyncSession, reader: User, user_id: int) -> bool:
    """Whether *reader* (and an agent's person) may be told who *user_id* is.

    Filtering by someone shown as "Someone" would name them.
    """
    return user_id in await meeting_participants.listable_by_viewers(session, reader, {user_id})


class MeetingService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def get_for_reader(
        self, session: AsyncSession, project: Project, number: int, reader: User, *, audit_as: Permission | None = None
    ) -> Meeting:
        """Meeting *number* of *project* if *reader* may open it; else 404, the same for a missing one.

        *audit_as* is the permission the meeting is read for, when a refusal
        is audited: a write's, or ``view_meetings`` for a read that is audited
        itself (a recording served). A 404 that only the person an agent acts
        for caused is then audited (``meeting_access.audit_hidden_write``);
        the answer stays 404.
        """
        clause = await visible_meetings_clause(session, reader)
        meeting = await session.scalar(
            select(Meeting).where(Meeting.project_id == project.id, Meeting.number == number, clause)
        )
        if meeting is None:
            if audit_as is not None:
                await audit_hidden_write(session, reader, audit_as, project.id, number)
            raise meeting_not_found()
        return meeting

    async def list_for_reader(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
        filters: MeetingFilters,
        offset: int,
        limit: int,
    ) -> tuple[list[Meeting], int]:
        """A page of the project's meetings *reader* may open, and how many there are; newest first by default."""
        stmt = select(Meeting).where(
            Meeting.project_id == project.id,
            await visible_meetings_clause(session, reader),
            *_filter_clauses(filters, reader),
        )
        if filters.participant_id is not None:
            if not await _may_list_user(session, reader, filters.participant_id):
                return [], 0
            stmt = stmt.where(
                select(MeetingParticipant.id)
                .where(
                    MeetingParticipant.meeting_id == Meeting.id,
                    MeetingParticipant.user_id == filters.participant_id,
                )
                .exists()
            )
        total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        order = (
            (Meeting.starts_at.asc(), Meeting.number.asc())
            if filters.ascending
            else (
                Meeting.starts_at.desc(),
                Meeting.number.desc(),
            )
        )
        rows = await session.execute(stmt.order_by(*order).offset(offset).limit(limit))
        return list(rows.scalars()), int(total)

    async def media_bytes(self, session: AsyncSession, project: Project, reader: User) -> int:
        """The size of the recordings of the project's meetings *reader* may open."""
        return await project_media_bytes(session, project.id, await visible_meetings_clause(session, reader))

    async def to_out(
        self, session: AsyncSession, project: Project, meetings: list[Meeting], reader: User
    ) -> list[MeetingOut]:
        """The response of *meetings* as *reader* sees them (participants named per the reader's user listing).

        Who verified the transcript and who deleted the recording acted on the meeting's record, so they are
        named as the transcript's history names people (``meeting_participants.actors_out``): only to
        readers inside the project. A private project's meeting author follows the same rule.
        Public project authors and participants follow the reader's user listing.
        """
        authors = {m.author_id for m in meetings if m.author_id is not None}
        participants, people = await meeting_participants.participants_out(
            session, reader, [m.id for m in meetings], authors if project.is_public else None
        )
        actor_ids = {uid for m in meetings for uid in (m.verified_by_id, m.media_deleted_by_id) if uid is not None}
        if not project.is_public:
            actor_ids.update(authors)
        actors = await meeting_participants.actors_out(session, reader, project.id, actor_ids)
        author_names = people if project.is_public else actors
        media = await media_out(session, project.key, meetings)
        return [
            MeetingOut(
                id=m.id,
                ref=meeting_ref(project.key, m.number),
                project_key=project.key,
                number=m.number,
                title=m.title,
                starts_at=m.starts_at.astimezone(UTC),
                ends_at=m.ends_at.astimezone(UTC) if m.ends_at is not None else None,
                timezone=m.timezone,
                location=m.location,
                status=cast("MeetingStatus", m.status),
                transcript_status=cast("TranscriptStatus", m.transcript_status),
                verified_by=actors.get(m.verified_by_id) if m.verified_by_id is not None else None,
                verified_at=m.verified_at,
                transcript_warning_counts=m.transcript_warning_counts,
                visibility=cast("MeetingVisibility", m.visibility),
                agenda=m.agenda,
                notes=m.notes,
                summary=m.summary,
                fixed_version_id=m.fixed_version_id,
                sprint_id=m.sprint_id,
                series_id=m.series_id,
                occurrence_at=m.occurrence_at,
                author=author_names.get(m.author_id) if m.author_id is not None else None,
                media=media.get(m.id),
                media_url=m.media_url,
                media_offset_ms=m.media_offset_ms,
                media_deleted_at=m.media_deleted_at,
                media_deleted_by=actors.get(m.media_deleted_by_id) if m.media_deleted_by_id is not None else None,
                media_rejected=rejection(m) is not None,
                media_rejected_reason=rejection(m),
                participants=participants.get(m.id, []),
                lock_version=m.lock_version,
                created_at=m.created_at,
                updated_at=m.updated_at,
            )
            for m in meetings
        ]

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def create(
        self,
        session: AsyncSession,
        project: Project,
        data: MeetingCreate,
        actor: User,
        *,
        occurrence: Occurrence | None = None,
    ) -> Meeting:
        """Create a meeting numbered next in *project*; the caller checked ``manage_meetings``.

        *occurrence* makes it the occurrence of a meeting series (``meeting_series_service``),
        with the participants the series resolved instead of ``data.participants``.
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, project.id)
        starts_at = to_utc(data.starts_at, data.timezone)
        ends_at = to_utc(data.ends_at, data.timezone) if data.ends_at is not None else None
        _check_times(starts_at, ends_at)
        await self._check_version(session, project, actor, data.fixed_version_id)
        await self._check_sprint(session, project, data.sprint_id)
        if occurrence is not None:
            wanted = list(occurrence.participants)
        else:
            wanted = await meeting_participants.resolve(session, project.id, data.participants, actor)
        number = int(
            await session.scalar(
                update(Project)
                .where(Project.id == project.id)
                .values(meeting_sequence=Project.meeting_sequence + 1)
                .returning(Project.meeting_sequence)
            )
            or 0
        )
        # The meeting's transcript lives in its conversation, numbered like the meeting (same transaction).
        conversation = await conversations.create(
            session, kind=conversations.KIND_MEETING, project_id=project.id, number=number, author_id=actor.id
        )
        meeting = Meeting(
            project_id=project.id,
            number=number,
            conversation_id=conversation.id,
            title=data.title,
            starts_at=starts_at,
            ends_at=ends_at,
            timezone=data.timezone,
            location=data.location or None,
            visibility=data.visibility,
            status=data.status,
            fixed_version_id=data.fixed_version_id,
            sprint_id=data.sprint_id,
            agenda=data.agenda,
            notes=data.notes,
            media_url=data.media_url,
            media_offset_ms=data.media_offset_ms,
            author_id=actor.id,
            series_id=occurrence.series_id if occurrence is not None else None,
            occurrence_at=occurrence.occurrence_at if occurrence is not None else None,
        )
        session.add(meeting)
        await session.flush()
        await meeting_participants.replace(session, meeting, wanted, actor)
        await self.sync_conversation_access(session, meeting)
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, meeting)
        await self._log(session, AuditEvent.MEETING_CREATED, meeting, actor)
        await domain_events.meeting_created(session, meeting, actor)
        return meeting

    async def update(self, session: AsyncSession, meeting: Meeting, data: MeetingUpdate, actor: User) -> Meeting:
        """Apply the fields *data* sets; 409 for a stale ``lock_version``, 422 for an end before the start.

        Checked again under the row lock (``meeting_access.recheck_under_lock``).
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        if data.lock_version != meeting.lock_version:
            raise ConflictError(_("The meeting was changed by someone else; reload it and try again"))
        sent = await self._requested(session, meeting, data, actor)
        changed = [name for name in UPDATABLE if name in sent and getattr(meeting, name) != sent[name]]
        if not changed:
            return meeting
        readers_before = await reader_ids(session, meeting)
        moved_by = sent["starts_at"] - meeting.starts_at if "starts_at" in changed else None
        for name in changed:
            setattr(meeting, name, sent[name])
        try:
            await session.flush()
        except StaleDataError as exc:
            raise ConflictError(_("The meeting was changed by someone else; reload it and try again")) from exc
        await session.refresh(meeting)
        await self._follow_in_conversation(session, meeting, changed, moved_by)
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, meeting)
        await self._log(session, AuditEvent.MEETING_UPDATED, meeting, actor, changed)
        await domain_events.meeting_updated(session, meeting, actor, changed, readers_before)
        return meeting

    async def _follow_in_conversation(
        self, session: AsyncSession, meeting: Meeting, changed: list[str], moved_by: timedelta | None
    ) -> None:
        """Keep the conversation in step with an update: the passages' times, the access."""
        if moved_by:  # a passage's time is the start plus its offset (its id, and so its partition, stay)
            await conversations.shift_passage_times(session, meeting.conversation_id, moved_by)
        if "visibility" in changed:
            await self.sync_conversation_access(session, meeting)

    async def replace_participants(
        self, session: AsyncSession, meeting: Meeting, entries: list[ParticipantIn], actor: User
    ) -> Meeting:
        """Make *entries* the meeting's participants under the row lock; the people added are notified.

        A change moves the meeting's ``lock_version``. Checked again under the
        row lock (``meeting_access.recheck_under_lock``), like every meeting write.
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        current = await meeting_participants.keys_of_meeting(session, meeting.id)
        wanted = await meeting_participants.resolve(session, meeting.project_id, entries, actor, current)
        readers_before = await reader_ids(session, meeting)
        result = await meeting_participants.replace(session, meeting, wanted, actor)
        if not result.changed:
            return meeting
        if meeting.visibility == VISIBILITY_PARTICIPANTS:
            await _externals.prune_orphans(session, meeting.project_id, result.removed_external_ids)
        await self._participants_changed(session, meeting, actor, readers_before, result.added_user_ids)
        return meeting

    async def update_with_participants(
        self,
        session: AsyncSession,
        meeting: Meeting,
        data: MeetingUpdate | None,
        entries: list[ParticipantIn] | None,
        actor: User,
    ) -> Meeting:
        """Apply *data* and replace the participants with *entries* in one transaction (either may be None).

        Each step checks again that the actor may still open the meeting, so
        the order keeps them in it: the people first when *data* makes an open
        meeting restricted (the actor may be adding themselves), the fields
        first otherwise (the actor may be leaving a meeting that stays
        restricted or is made open). With both, the row lock is taken first,
        so ``data.lock_version`` is checked against the meeting both steps change.
        """
        if data is not None and entries is not None:
            await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
            await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
            if data.lock_version != meeting.lock_version:
                raise ConflictError(_("The meeting was changed by someone else; reload it and try again"))
            if data.visibility == VISIBILITY_PARTICIPANTS and meeting.visibility != VISIBILITY_PARTICIPANTS:
                meeting = await self.replace_participants(session, meeting, entries, actor)
                data, entries = data.model_copy(update={"lock_version": meeting.lock_version}), None
        if data is not None:
            meeting = await self.update(session, meeting, data, actor)
        if entries is not None:
            meeting = await self.replace_participants(session, meeting, entries, actor)
        return meeting

    async def add_participant(
        self, session: AsyncSession, meeting: Meeting, key: meeting_participants.PersonKey, actor: User
    ) -> bool:
        """Add one person (``("user", id)`` or ``("external", id)``) as an attendee unless they are one already.

        For a caller that resolved and checked the person itself (the speaker
        mapping) and holds the meeting's row lock. Whether a row was added.
        """
        readers_before = await reader_ids(session, meeting)
        if not await meeting_participants.add(session, meeting, key, actor):
            return False
        added = (key[1],) if key[0] == "user" else ()
        await self._participants_changed(session, meeting, actor, readers_before, added)
        return True

    async def _participants_changed(
        self,
        session: AsyncSession,
        meeting: Meeting,
        actor: User,
        readers_before: set[int],
        added_user_ids: tuple[int, ...],
    ) -> None:
        """Touch the meeting, check the agent's person still opens it, audit and announce the change."""
        # Touch the meeting: its lock_version moves, so an editor holding the old one reloads.
        meeting.updated_at = func.now()
        await session.flush()
        await session.refresh(meeting)
        await self.sync_conversation_access(session, meeting)
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, meeting)
        await self._log(session, AuditEvent.MEETING_UPDATED, meeting, actor, ["participants"])
        await domain_events.meeting_updated(
            session, meeting, actor, ["participants"], readers_before, added_user_ids=added_user_ids
        )

    async def sync_conversation_access(self, session: AsyncSession, meeting: Meeting) -> None:
        """Mirror who may open *meeting* into its conversation (``meeting_conversation.sync_access``).

        Every change of the roster, the visibility or the author calls this in its own transaction.
        """
        await sync_access(session, meeting)

    async def delete(self, session: AsyncSession, meeting: Meeting, actor: User) -> None:
        """Delete the meeting with its participants, links, transcript and media file.

        Participants and meeting links go by cascade. The transcript is in the
        meeting's conversation (schema ``conv``, no foreign key across): its
        passage links and the conversation are deleted here, under the
        meeting's row lock, before the meeting row.

        Checked again under the row lock, so an actor or an agent's person who
        loses the meeting meanwhile (dropped from it, or it was made
        restricted) stops the delete. External people only this restricted
        meeting named (participants or mapped speakers) go with it
        (``ExternalParticipantService.prune_orphans``).
        """
        await guard(session, actor, Permission.DELETE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.DELETE_MEETINGS, meeting)
        await conversations.retention.refuse_held(session, meeting.conversation_id, meeting.project_id, actor)
        restricted = meeting.visibility == VISIBILITY_PARTICIPANTS
        externals = await meeting_participants.external_ids_of(session, meeting.id) if restricted else []
        readers = await reader_ids(session, meeting)
        await self._log(session, AuditEvent.MEETING_DELETED, meeting, actor)
        await domain_events.meeting_deleted(session, meeting, actor, readers)
        await remove_media_file(session, meeting, actor)
        await delete_transcript(session, meeting.conversation_id)
        await forget_meeting(session, meeting.id)
        await session.delete(meeting)
        await session.flush()
        await _externals.prune_orphans(session, meeting.project_id, externals)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _requested(
        self, session: AsyncSession, meeting: Meeting, data: MeetingUpdate, actor: User
    ) -> dict[str, Any]:
        """The fields *data* sets, times in UTC, version, sprint and times checked against the meeting."""
        sent = data.model_dump(exclude_unset=True, exclude={"lock_version"})
        zone = sent.get("timezone") or meeting.timezone
        for name in ("starts_at", "ends_at"):
            if sent.get(name) is not None:
                sent[name] = to_utc(sent[name], zone)
        project = await session.get(Project, meeting.project_id)
        if project is not None:
            await self._check_version(session, project, actor, sent.get("fixed_version_id"))
            await self._check_sprint(session, project, sent.get("sprint_id"))
        _check_times(sent.get("starts_at", meeting.starts_at), sent.get("ends_at", meeting.ends_at))
        return sent

    async def _check_version(
        self, session: AsyncSession, project: Project, actor: User, version_id: int | None
    ) -> None:
        """422 unless the actor, and the person an agent acts for, may both see the version from *project*."""
        if version_id is None:
            return
        from specivo.services.version_service import VersionService

        versions = VersionService()
        for viewer in await nameable_users.viewers(session, actor):
            if await versions.get_visible(session, project, viewer, version_id) is None:
                raise ValidationError(_("Unknown version"), field="fixed_version_id")

    async def _check_sprint(self, session: AsyncSession, project: Project, sprint_id: int | None) -> None:
        if sprint_id is None:
            return
        found = await session.scalar(select(Sprint.id).where(Sprint.id == sprint_id, Sprint.project_id == project.id))
        if found is None:
            raise ValidationError(_("Unknown sprint"), field="sprint_id")

    async def _log(
        self,
        session: AsyncSession,
        event: AuditEvent,
        meeting: Meeting,
        actor: User,
        changed: list[str] | None = None,
    ) -> None:
        details: dict[str, Any] = {"number": meeting.number, "visibility": meeting.visibility}
        if changed is not None:
            details["changed"] = list(changed)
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
