"""Meeting series: create, read, change and delete a series; list its occurrences; materialise one.

The router checks the module and the permission (``meeting_access.require_access``)
and finds the series the caller may open (``meeting_series_access``); the
service does the rest:

- **Rule**: kept in the engine's shape and checked by expanding it
  (``meeting_series_rule``); an incoherent rule is 422 with the engine's
  message. ``dtstart`` without an offset is wall-clock time in ``timezone``.
- **People and topics**: default participants are users (active, one the
  writer and an agent's person may list) or external participants of the
  project the writer sees, by id; topics are issues of the project both may
  see. Anything else is the same 422, so neither can be probed. ``participants``
  and ``topics`` are replaced as a whole.
- **Occurrences** (:meth:`MeetingSeriesService.occurrences`) are the engine's,
  in a window of at most a year; each is virtual, or materialised when a
  meeting of the series holds it. A materialised meeting the reader may open
  is listed at its own time (it may have been moved), with its status and
  number; one they may not open is listed as if it did not exist, its
  occurrence as a virtual one (materialising it is refused as not found: an
  accepted leak, ADR 0004).
- **Materialising** (:meth:`MeetingSeriesService.materialise`) creates the
  meeting of one occurrence with the series' title, duration, location, zone,
  visibility and participants, or returns the one that exists, under the
  series' row lock, so two calls at once get the same meeting and neither an
  error (``uq_meetings_series_occurrence`` stays the last guard). ``cancel``
  creates it cancelled, or cancels the existing one.
- **Changing the series** changes only the occurrences not materialised yet:
  a meeting already created keeps its time, title and people. One the new
  rule no longer has is listed in ``off_rule_meetings``
  (``meeting_series_off_rule``), never moved or cancelled.
- **Deleting a series** keeps its meetings (``series_id`` becomes NULL); its
  participants, topics and speaker memory go.

Writes to an existing series (update, delete, materialise) run the "on behalf of" guard, then take the
series' row lock and recheck access for the writer and an agent's person
(``meeting_series_access.recheck_under_lock``). A hidden series returns 404.
A visible series whose write permission was revoked returns 403. They are audited (``meeting_series_*``:
ids, visibility and field names; never the name or title), with the principal
(``on_behalf_of`` or ``autonomous``). Participants and topics carry the
writer's provenance.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from specivo.core.exceptions import AppError, ConflictError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.models.meeting import (
    STATUS_CANCELLED,
    STATUS_HELD,
    STATUS_SCHEDULED,
    VISIBILITY_PARTICIPANTS,
    ExternalParticipant,
    Meeting,
)
from specivo.models.meeting_series import (
    MeetingSeries,
    MeetingSeriesParticipant,
    MeetingSeriesSpeaker,
    MeetingSeriesTopic,
)
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.meeting import (
    ExternalParticipantOut,
    MeetingCreate,
    MeetingStatus,
    MeetingUpdate,
    MeetingVisibility,
    ParticipantIn,
    ParticipantOut,
    ParticipantRole,
)
from specivo.schemas.meeting_series import (
    DEFAULT_WINDOW_DAYS,
    MAX_WINDOW_DAYS,
    MeetingSeriesCreate,
    MeetingSeriesOut,
    MeetingSeriesUpdate,
    OccurrenceOut,
    SeriesParticipantIn,
    SeriesRecurrence,
    TopicOut,
)
from specivo.services import meeting_participants, meeting_series_rule
from specivo.services.entity_link_types import ISSUE, meeting_ref
from specivo.services.external_participant_service import ExternalParticipantService
from specivo.services.meeting_access import audit_hidden_write, meeting_not_found
from specivo.services.meeting_access import recheck_under_lock as recheck_meeting
from specivo.services.meeting_link_service import resolve_target
from specivo.services.meeting_series_access import guard, person_sees, recheck_under_lock, visible_series_clause
from specivo.services.meeting_series_agenda import AgendaFor, issue_cards
from specivo.services.meeting_series_off_rule import off_rule_meetings
from specivo.services.meeting_service import MeetingService, Occurrence, principal_details
from specivo.services.meeting_visibility import visible_ids, visible_meetings_clause
from specivo.services.permission_service import Permission
from specivo.services.provenance import stamp
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: Fields a ``PATCH`` may change on the series row, in the order audit rows name them.
UPDATABLE = (
    "name",
    "title",
    "duration_minutes",
    "location",
    "dtstart",
    "timezone",
    "recurrence",
    "enabled",
    "visibility",
)
#: Fields that change the occurrences.
RULE_FIELDS = frozenset({"dtstart", "timezone", "recurrence"})
#: How far ahead the next occurrence is looked for.
NEXT_WITHIN = timedelta(days=MAX_WINDOW_DAYS)

_audit = SecurityAuditService()
_meetings = MeetingService()
_externals = ExternalParticipantService()


def _unknown_topic() -> ValidationError:
    return ValidationError(_("Unknown issue"), field="topics")


def _not_an_occurrence() -> AppError:
    return AppError(
        code="not_an_occurrence",
        message=_("The series has no occurrence at this time."),
        status_code=422,
        field="occurrence_at",
    )


def _stale() -> ConflictError:
    return ConflictError(_("The meeting series was changed by someone else; reload it and try again"))


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def window(start: datetime | None, end: datetime | None, now: datetime) -> tuple[datetime, datetime]:
    """``[start, end]`` in UTC (a value without an offset is UTC): from *now*, 90 days by default.

    422 when it ends before it starts or is longer than a year.
    """
    start = _utc(start or now)
    end = _utc(end) if end is not None else start + timedelta(days=DEFAULT_WINDOW_DAYS)
    if end < start:
        raise ValidationError(_("The window ends before it starts"), field="to")
    if end - start > timedelta(days=MAX_WINDOW_DAYS):
        raise ValidationError(_("The window is longer than a year"), field="to")
    return start, end


async def _cancel_occurrence(session: AsyncSession, meeting: Meeting, actor: User) -> Meeting:
    await recheck_meeting(session, actor, Permission.MANAGE_MEETINGS, meeting)
    if meeting.status == STATUS_HELD:
        raise AppError(
            code="occurrence_held",
            message=_("The meeting was held; it cannot be cancelled."),
            status_code=422,
            field="occurrence_at",
        )
    if meeting.status == STATUS_CANCELLED:
        return meeting
    data = MeetingUpdate(lock_version=meeting.lock_version, status=STATUS_CANCELLED)
    return await _meetings.update(session, meeting, data, actor)


class MeetingSeriesService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def list_for_reader(
        self, session: AsyncSession, project: Project, reader: User, offset: int, limit: int, query: str = ""
    ) -> tuple[list[MeetingSeries], int]:
        """A page of the project's series *reader* may open, by name, and how many there are.

        *query* keeps the series whose name contains it, ignoring case.
        """
        stmt = select(MeetingSeries).where(
            MeetingSeries.project_id == project.id, await visible_series_clause(session, reader)
        )
        if query.strip():
            escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            stmt = stmt.where(MeetingSeries.name.ilike(f"%{escaped}%", escape="\\"))
        total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = await session.scalars(stmt.order_by(MeetingSeries.name, MeetingSeries.id).offset(offset).limit(limit))
        return list(rows.all()), int(total)

    async def to_out(
        self,
        session: AsyncSession,
        project: Project,
        series: Sequence[MeetingSeries],
        reader: User,
        now: datetime,
        off_rule: dict[int, list[Meeting]] | None = None,
    ) -> list[MeetingSeriesOut]:
        """The response of *series* as *reader* sees them.

        *off_rule* is ``off_rule_meetings`` already worked out by the caller (the series page needs the
        meetings themselves); None works it out here.
        """
        ids = [s.id for s in series]
        participants, people = await self._participants_out(session, reader, ids, {s.author_id for s in series})
        topics, hidden_topics = await self._topics_out(session, reader, ids)
        cancelled = await self._cancelled(session, ids, reader)
        if off_rule is None:
            off_rule = await off_rule_meetings(session, series, reader, now)
        return [
            MeetingSeriesOut(
                id=s.id,
                project_key=project.key,
                name=s.name,
                title=s.title,
                duration_minutes=s.duration_minutes,
                location=s.location,
                dtstart=s.dtstart.astimezone(UTC),
                timezone=s.timezone,
                recurrence=SeriesRecurrence.model_validate(s.recurrence),
                enabled=s.enabled,
                visibility=cast("MeetingVisibility", s.visibility),
                author=people.get(s.author_id) if s.author_id is not None else None,
                participants=participants.get(s.id, []),
                topics=topics.get(s.id, []),
                hidden_topics=hidden_topics.get(s.id, 0),
                next_occurrence_at=self._next(s, now, cancelled.get(s.id, set())),
                off_rule_meetings=[m.number for m in off_rule.get(s.id, [])],
                lock_version=s.lock_version,
                created_at=s.created_at,
                updated_at=s.updated_at,
            )
            for s in series
        ]

    def _next(self, series: MeetingSeries, now: datetime, cancelled: set[datetime]) -> datetime | None:
        if not series.enabled:
            return None
        found = meeting_series_rule.expand(series, now, now + NEXT_WITHIN)
        return next((at for at in found if at not in cancelled), None)

    async def next_occurrence(
        self, session: AsyncSession, series: MeetingSeries, now: datetime, reader: User
    ) -> datetime | None:
        """The first occurrence from *now* on, within a year, not cancelled as far as *reader* can tell."""
        cancelled = await self._cancelled(session, [series.id], reader)
        return self._next(series, now, cancelled.get(series.id, set()))

    async def agenda_for_occurrence(
        self, session: AsyncSession, series: MeetingSeries, occurrence_at: datetime | None, reader: User, now: datetime
    ) -> AgendaFor:
        """What the agenda of *occurrence_at* (else the next occurrence not cancelled) is computed for.

        The occurrence's meeting counts only when *reader* may open it.
        """
        if occurrence_at is not None:
            at: datetime | None = _utc(meeting_series_rule.anchor(occurrence_at, series.timezone))
        else:
            at = await self.next_occurrence(session, series, now, reader)
        meeting = None
        if at is not None:
            # Only a meeting the reader may open counts: a hidden one answers exactly like none.
            meeting = await session.scalar(
                select(Meeting).where(
                    Meeting.series_id == series.id,
                    Meeting.occurrence_at == at,
                    await visible_meetings_clause(session, reader),
                )
            )
            if meeting is None and not meeting_series_rule.is_occurrence(series, at):
                raise _not_an_occurrence()
        return AgendaFor(series, at, meeting)

    async def agenda_for_meeting(self, session: AsyncSession, meeting: Meeting, reader: User) -> AgendaFor:
        """What the agenda of *meeting* (which *reader* may open) is computed for: its series only if they open it."""
        series = None
        if meeting.series_id is not None:
            series = await session.scalar(
                select(MeetingSeries).where(
                    MeetingSeries.id == meeting.series_id, await visible_series_clause(session, reader)
                )
            )
        return AgendaFor(series, meeting.occurrence_at if series is not None else None, meeting)

    async def _cancelled(
        self, session: AsyncSession, series_ids: Sequence[int], reader: User
    ) -> dict[int, set[datetime]]:
        """The cancelled occurrences of each series, among the meetings *reader* may open."""
        if not series_ids:
            return {}
        rows = await session.execute(
            select(Meeting.series_id, Meeting.occurrence_at).where(
                Meeting.series_id.in_(series_ids),
                Meeting.status == STATUS_CANCELLED,
                await visible_meetings_clause(session, reader),
            )
        )
        out: dict[int, set[datetime]] = {}
        for series_id, at in rows.all():
            if series_id is not None and at is not None:
                out.setdefault(series_id, set()).add(at)
        return out

    async def _participants_out(
        self, session: AsyncSession, reader: User, ids: Sequence[int], authors: set[int | None]
    ) -> tuple[dict[int, list[ParticipantOut]], dict[int, Any]]:
        rows = (
            await session.execute(
                select(MeetingSeriesParticipant, ExternalParticipant)
                .outerjoin(
                    ExternalParticipant, ExternalParticipant.id == MeetingSeriesParticipant.external_participant_id
                )
                .where(MeetingSeriesParticipant.series_id.in_(ids))
                .order_by(MeetingSeriesParticipant.series_id, MeetingSeriesParticipant.id)
            )
        ).all()
        user_ids = {row.user_id for row, _ext in rows if row.user_id is not None}
        user_ids |= {uid for uid in authors if uid is not None}
        people = await meeting_participants.people_out(session, reader, user_ids)
        out: dict[int, list[ParticipantOut]] = {}
        for row, external in rows:
            out.setdefault(row.series_id, []).append(
                ParticipantOut(
                    id=row.id,
                    role=cast("ParticipantRole", row.role),
                    user=people.get(row.user_id) if row.user_id is not None else None,
                    external=ExternalParticipantOut.model_validate(external) if external is not None else None,
                )
            )
        return out, people

    async def _topics_out(
        self, session: AsyncSession, reader: User, ids: Sequence[int]
    ) -> tuple[dict[int, list[TopicOut]], dict[int, int]]:
        """The standing topics of each series *reader* may see, and how many more each keeps hidden from them.

        Hidden is what an edit by *reader* keeps (``_replace_topics``): the same ``issue_cards`` rule.
        """
        pairs = list(
            (
                await session.execute(
                    select(MeetingSeriesTopic.series_id, MeetingSeriesTopic.issue_id)
                    .where(MeetingSeriesTopic.series_id.in_(ids))
                    .order_by(MeetingSeriesTopic.id)
                )
            ).all()
        )
        cards = {card.issue_id: card for card in await issue_cards(session, reader, [issue for _s, issue in pairs])}
        out: dict[int, list[TopicOut]] = {}
        hidden: dict[int, int] = {}
        for series_id, issue_id in pairs:
            if (card := cards.get(issue_id)) is not None:
                out.setdefault(series_id, []).append(TopicOut(**card.out.model_dump(), closed=card.closed))
            else:
                hidden[series_id] = hidden.get(series_id, 0) + 1
        return out, hidden

    async def occurrences(
        self, session: AsyncSession, series: MeetingSeries, start: datetime, end: datetime, reader: User
    ) -> list[OccurrenceOut]:
        """The occurrences of *series* in ``[start, end]``; see the module docstring."""
        virtual = meeting_series_rule.expand(series, start, end) if series.enabled else []
        meetings = list(
            (
                await session.scalars(
                    select(Meeting).where(
                        Meeting.series_id == series.id,
                        or_(Meeting.occurrence_at.between(start, end), Meeting.starts_at.between(start, end)),
                    )
                )
            ).all()
        )
        opened = await visible_ids(session, reader, [m.id for m in meetings])
        project_key = await session.scalar(select(Project.key).where(Project.id == series.project_id)) or ""
        # A meeting the reader may not open is listed as if it did not exist: its occurrence stays a virtual one.
        shown = [m for m in meetings if m.id in opened]
        taken = {m.occurrence_at for m in shown}
        duration = timedelta(minutes=series.duration_minutes)
        items = [_virtual(at, duration) for at in virtual if at not in taken]
        items += [_materialised(m, project_key) for m in shown]
        return sorted(items, key=lambda item: (item.starts_at, item.occurrence_at))

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def create(
        self, session: AsyncSession, project: Project, data: MeetingSeriesCreate, actor: User
    ) -> MeetingSeries:
        """Create a series in *project*; the caller checked ``manage_meetings``."""
        dtstart = meeting_series_rule.anchor(data.dtstart, data.timezone)
        series = MeetingSeries(
            project_id=project.id,
            name=data.name,
            title=data.title or data.name,
            duration_minutes=data.duration_minutes,
            location=data.location or None,
            dtstart=dtstart,
            timezone=data.timezone,
            recurrence=meeting_series_rule.stored(data.recurrence, data.timezone),
            enabled=data.enabled,
            visibility=data.visibility,
            author_id=actor.id,
        )
        meeting_series_rule.check(series)
        topic_ids = await self._resolve_topics(session, project, data.topics, actor)
        await guard(session, actor, Permission.MANAGE_MEETINGS, project.id, items=[(ISSUE, i) for i in topic_ids])
        wanted = await self._resolve_people(session, project.id, data.participants, actor)
        session.add(series)
        await session.flush()
        await self._replace_people(session, series, wanted, actor)
        await self._replace_topics(session, series, topic_ids, actor)
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, series)
        await self._log(session, AuditEvent.MEETING_SERIES_CREATED, series, actor)
        return series

    async def update(
        self, session: AsyncSession, project: Project, series: MeetingSeries, data: MeetingSeriesUpdate, actor: User
    ) -> MeetingSeries:
        """Apply the fields *data* sets; 409 for a stale ``lock_version``, 422 for an incoherent rule."""
        await guard(session, actor, Permission.MANAGE_MEETINGS, project.id, series=series)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, series)
        if data.lock_version != series.lock_version:
            raise _stale()
        sent = self._requested(series, data)
        changed = [name for name in UPDATABLE if name in sent and getattr(series, name) != sent[name]]
        wanted, topic_ids = await self._resolve_lists(session, project, series, data, actor)
        for name in changed:
            setattr(series, name, sent[name])
        if RULE_FIELDS & set(changed):
            meeting_series_rule.check(series)
        changed += await self._replace_lists(session, series, wanted, topic_ids, actor)
        if not changed:
            return series
        await self._touch(session, series)
        await person_sees(session, actor, Permission.MANAGE_MEETINGS, series)
        await self._log(session, AuditEvent.MEETING_SERIES_UPDATED, series, actor, changed)
        return series

    async def _resolve_lists(
        self, session: AsyncSession, project: Project, series: MeetingSeries, data: MeetingSeriesUpdate, actor: User
    ) -> tuple[list[meeting_participants.Wanted] | None, list[int] | None]:
        """The participants and topics *data* replaces (None: left alone), checked and guarded.

        Under the series' row lock: the request may name its current participants as a read showed them.
        """
        topic_ids = None
        if data.topics is not None:
            topic_ids = await self._resolve_topics(session, project, data.topics, actor)
            await guard(session, actor, Permission.MANAGE_MEETINGS, project.id, items=[(ISSUE, i) for i in topic_ids])
        wanted = None
        if data.participants is not None:
            current = await self._people_keys(session, series)
            wanted = await self._resolve_people(session, project.id, data.participants, actor, current)
        return wanted, topic_ids

    async def _replace_lists(
        self,
        session: AsyncSession,
        series: MeetingSeries,
        wanted: list[meeting_participants.Wanted] | None,
        topic_ids: list[int] | None,
        actor: User,
    ) -> list[str]:
        """Replace the lists given (None: left alone); the names of those that changed."""
        changed = []
        if wanted is not None and await self._replace_people(session, series, wanted, actor):
            changed.append("participants")
        if topic_ids is not None and await self._replace_topics(session, series, topic_ids, actor):
            changed.append("topics")
        return changed

    async def _touch(self, session: AsyncSession, series: MeetingSeries) -> None:
        """Move the series' ``lock_version`` and ``updated_at`` (409 when someone else changed it meanwhile)."""
        series.updated_at = func.now()
        try:
            await session.flush()
        except StaleDataError as exc:
            raise _stale() from exc
        await session.refresh(series)

    def _requested(self, series: MeetingSeries, data: MeetingSeriesUpdate) -> dict[str, Any]:
        """The row fields *data* sets, in the shape the row keeps them."""
        sent = data.model_dump(exclude_unset=True, exclude={"lock_version", "participants", "topics", "recurrence"})
        zone = sent.get("timezone") or series.timezone
        # A new zone alone keeps the wall-clock time of the anchor and of ``until`` (10:00 stays 10:00).
        dtstart = sent.get("dtstart", meeting_series_rule.wall_clock(series.dtstart, series.timezone))
        sent["dtstart"] = meeting_series_rule.anchor(dtstart, zone)
        rule = data.recurrence or meeting_series_rule.in_wall_clock(series.recurrence, series.timezone)
        sent["recurrence"] = meeting_series_rule.stored(rule, zone)
        if "title" in sent and not sent["title"]:
            sent["title"] = sent.get("name") or series.name
        if "location" in sent:
            sent["location"] = sent["location"] or None
        return sent

    async def delete(self, session: AsyncSession, series: MeetingSeries, actor: User) -> None:
        """Delete the series; its meetings stay (``series_id`` becomes NULL), its memory and topics go.

        External people only this restricted series named go with it (``ExternalParticipantService.prune_orphans``).
        """
        await guard(session, actor, Permission.DELETE_MEETINGS, series.project_id, series=series)
        await recheck_under_lock(session, actor, Permission.DELETE_MEETINGS, series)
        # Series, then its meetings (the order materialising takes), then the full row lock of the delete.
        await session.execute(
            select(Meeting.id).where(Meeting.series_id == series.id).order_by(Meeting.id).with_for_update()
        )
        await session.refresh(series, with_for_update=True)
        guests = await _guests_of(session, series)
        await self._log(session, AuditEvent.MEETING_SERIES_DELETED, series, actor)
        await session.delete(series)
        await session.flush()
        await _prune(session, series, guests)

    async def materialise(
        self,
        session: AsyncSession,
        project: Project,
        series: MeetingSeries,
        occurrence_at: datetime,
        actor: User,
        *,
        cancel: bool = False,
    ) -> tuple[Meeting, bool]:
        """The meeting of the occurrence at *occurrence_at*, created if needed; and whether it was created.

        Under the series' row lock: a second call for the same occurrence
        waits and returns the first one's meeting. An existing meeting the
        actor may not open is 404 (``meeting_not_found``).
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, project.id, series=series)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, series)
        at = _utc(meeting_series_rule.anchor(occurrence_at, series.timezone))
        existing = await session.scalar(
            select(Meeting).where(Meeting.series_id == series.id, Meeting.occurrence_at == at)
        )
        if existing is not None:
            if not await visible_ids(session, actor, [existing.id]):
                await audit_hidden_write(session, actor, Permission.MANAGE_MEETINGS, project.id, existing.number)
                raise meeting_not_found()
            if cancel:
                existing = await _cancel_occurrence(session, existing, actor)
            return existing, False
        if not series.enabled:
            raise AppError(
                code="series_disabled",
                message=_("The meeting series is paused; enable it first."),
                status_code=422,
            )
        if not meeting_series_rule.is_occurrence(series, at):
            raise _not_an_occurrence()
        meeting = await _meetings.create(
            session,
            project,
            MeetingCreate(
                title=series.title,
                starts_at=at,
                ends_at=at + timedelta(minutes=series.duration_minutes),
                timezone=series.timezone,
                location=series.location,
                visibility=cast("MeetingVisibility", series.visibility),
                status=STATUS_CANCELLED if cancel else STATUS_SCHEDULED,
            ),
            actor,
            occurrence=Occurrence(series.id, at, tuple(await self._series_people(session, series, actor))),
        )
        return meeting, True

    # ------------------------------------------------------------------
    # People and topics
    # ------------------------------------------------------------------

    async def _resolve_people(
        self,
        session: AsyncSession,
        project_id: int,
        entries: Sequence[SeriesParticipantIn],
        actor: User,
        current: Collection[meeting_participants.PersonKey] = (),
    ) -> list[meeting_participants.Wanted]:
        """The people *entries* name, checked as a meeting's participants are (422 for an unknown id).

        *current* are the series' participants (none for a new series).
        """
        as_meeting = [
            ParticipantIn(user_id=e.user_id, external_participant_id=e.external_participant_id, role=e.role)
            for e in entries
        ]
        return await meeting_participants.resolve(session, project_id, as_meeting, actor, current)

    async def _people_keys(self, session: AsyncSession, series: MeetingSeries) -> set[meeting_participants.PersonKey]:
        """The people of the series' participant rows."""
        rows = await session.scalars(
            select(MeetingSeriesParticipant).where(MeetingSeriesParticipant.series_id == series.id)
        )
        return {meeting_participants.key_of(row) for row in rows}

    async def _series_people(
        self, session: AsyncSession, series: MeetingSeries, actor: User
    ) -> list[meeting_participants.Wanted]:
        """The series' participants a new meeting gets: those the actor (and an agent's person) may still name.

        Users must be active and listable, guests of the project visible to
        them (checked under the project's guest lock, so a prune cannot take
        one away before the insert). Anyone else is left out, not refused:
        the actor did not name them.
        """
        rows = list(
            await session.scalars(
                select(MeetingSeriesParticipant)
                .where(MeetingSeriesParticipant.series_id == series.id)
                .order_by(MeetingSeriesParticipant.id)
            )
        )
        wanted = [meeting_participants.Wanted(meeting_participants.key_of(row), row.role) for row in rows]
        allowed = await meeting_participants.still_nameable(session, series.project_id, [w.key for w in wanted], actor)
        return [w for w in wanted if w.key in allowed]

    async def _replace_people(
        self, session: AsyncSession, series: MeetingSeries, wanted: Sequence[meeting_participants.Wanted], actor: User
    ) -> bool:
        """Make *wanted* the series' participants; whether anything changed.

        Users the actor may not list stay, as on a meeting (``meeting_participants.plan``).
        """
        rows = await session.scalars(
            select(MeetingSeriesParticipant).where(MeetingSeriesParticipant.series_id == series.id)
        )
        current = {meeting_participants.key_of(row): row for row in rows}
        gone, new, recast = await meeting_participants.plan(session, actor, current, wanted)
        if gone:
            await session.execute(
                delete(MeetingSeriesParticipant).where(MeetingSeriesParticipant.id.in_([row.id for row in gone]))
            )
        session.add_all(_participant_row(series, item, actor) for item in new)
        for row, role in recast:
            row.role = role
        await session.flush()
        await _prune(session, series, [row.external_participant_id for row in gone])
        return bool(gone or new or recast)

    async def _resolve_topics(
        self, session: AsyncSession, project: Project, refs: Sequence[str], actor: User
    ) -> list[int]:
        """The ids of the issues *refs* name: of the project, seen by the actor and an agent's person (else 422)."""
        ids: list[int] = []
        for ref in dict.fromkeys(refs):
            try:
                kind, issue_id = await resolve_target(session, actor, ref)
            except (AppError, ValueError) as exc:
                raise _unknown_topic() from exc
            if kind != ISSUE:
                raise _unknown_topic()
            ids.append(issue_id)
        if ids:
            in_project = set(
                await session.scalars(select(Issue.id).where(Issue.id.in_(ids), Issue.project_id == project.id))
            )
            seen = {card.issue_id for card in await issue_cards(session, actor, ids)}
            if not set(ids) <= in_project & seen:
                raise _unknown_topic()
        return ids

    async def _replace_topics(
        self, session: AsyncSession, series: MeetingSeries, issue_ids: Sequence[int], actor: User
    ) -> bool:
        """Make *issue_ids* the series' standing topics; whether anything changed.

        Topics the actor (or an agent's person) may not see stay, as hidden participants do: a
        writer cannot name them, so leaving them out of the list does not remove them.
        """
        current = {
            row.issue_id: row
            for row in await session.scalars(
                select(MeetingSeriesTopic).where(MeetingSeriesTopic.series_id == series.id)
            )
        }
        # Only topics the actor sees can be dropped by leaving them out.
        removable = {card.issue_id for card in await issue_cards(session, actor, list(current))} - set(issue_ids)
        gone = [current[issue_id].id for issue_id in removable]
        if gone:
            await session.execute(delete(MeetingSeriesTopic).where(MeetingSeriesTopic.id.in_(gone)))
        new = [i for i in issue_ids if i not in current]
        session.add_all(MeetingSeriesTopic(series_id=series.id, issue_id=i, **stamp(actor).columns()) for i in new)
        await session.flush()
        return bool(gone or new)

    async def _log(
        self,
        session: AsyncSession,
        event: AuditEvent,
        series: MeetingSeries,
        actor: User,
        changed: list[str] | None = None,
    ) -> None:
        details: dict[str, Any] = {"series_id": series.id, "visibility": series.visibility}
        if changed is not None:
            details["changed"] = list(changed)
        details.update(principal_details(actor))
        await _audit.log_event(
            session,
            event,
            user_id=actor.id,
            resource_type="meeting_series",
            resource_id=series.id,
            project_id=series.project_id,
            details=details,
        )


def _virtual(at: datetime, duration: timedelta) -> OccurrenceOut:
    """An occurrence no meeting holds yet, at the rule's time."""
    return OccurrenceOut(occurrence_at=at, starts_at=at, ends_at=at + duration, materialised=False)


def _materialised(meeting: Meeting, project_key: str) -> OccurrenceOut:
    """A materialised occurrence the reader may open: at the meeting's own time, with its status and number."""
    return OccurrenceOut(
        occurrence_at=(meeting.occurrence_at or meeting.starts_at).astimezone(UTC),
        starts_at=meeting.starts_at.astimezone(UTC),
        ends_at=meeting.ends_at.astimezone(UTC) if meeting.ends_at is not None else None,
        materialised=True,
        status=cast("MeetingStatus", meeting.status),
        meeting_ref=meeting_ref(project_key, meeting.number),
        meeting_number=meeting.number,
    )


async def _prune(session: AsyncSession, series: MeetingSeries, guest_ids: Sequence[int | None]) -> None:
    """Delete the guests a restricted series stopped naming that nothing else names (as a restricted meeting does)."""
    if series.visibility == VISIBILITY_PARTICIPANTS:
        await _externals.prune_orphans(session, series.project_id, [g for g in guest_ids if g is not None])


async def _guests_of(session: AsyncSession, series: MeetingSeries) -> list[int]:
    """The external people *series* names: default participants and its speaker memory."""
    ids: set[int] = set()
    for model in (MeetingSeriesParticipant, MeetingSeriesSpeaker):
        rows = await session.scalars(
            select(model.external_participant_id).where(
                model.series_id == series.id, model.external_participant_id.is_not(None)
            )
        )
        ids |= {eid for eid in rows if eid is not None}
    return sorted(ids)


def _participant_row(series: MeetingSeries, item: meeting_participants.Wanted, actor: User) -> MeetingSeriesParticipant:
    kind, person_id = item.key
    return MeetingSeriesParticipant(
        series_id=series.id,
        user_id=person_id if kind == "user" else None,
        external_participant_id=person_id if kind == "external" else None,
        role=item.role,
        **stamp(actor).columns(),
    )
