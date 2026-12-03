"""Speakers of a meeting's transcript: who each label is, matched automatically or mapped by hand.

A transcript names its speakers by label ("Alex Kim", ``SPEAKER_01``); each
distinct label is a ``meeting_speakers`` row (``transcript_service``). A label
is mapped to a user, to an external participant of the project, or to nobody.

Automatic matching (:meth:`SpeakerService.auto_match`)
    Runs at the end of every import, under the meeting's row lock, for the
    labels nobody has mapped yet (``mapped_by`` null). A mapping anyone made
    (``person``, ``agent``, also "nobody"), or that an earlier match or the
    series made, is never changed, so running it again changes nothing. A
    label matches only on an exact, unique match of its normalised form
    (case-folded, whitespace collapsed; ``models.passage.normalize_label``),
    in this order, the first step that finds anyone deciding:

    1. the series memory (hooks registered with :func:`register_series_memory`;
       the meeting series fills it), mapped as ``series``;
    2. the meeting's participants by name (users by display name, external
       participants of the meeting by name), then its users by login;
    3. the project's members (directly or through a group) by display name,
       then by login;
    4. the project's external participants by name.

    A step that finds two or more people leaves the label unmapped: a later,
    wider step would only guess. Candidates are read only for the names of
    the pending labels, so a large directory is not loaded or locked. A
    remembered person counts only when they pass the same checks as the
    other steps. Diarisation labels (``SPEAKER_00``,
    ``Speaker 1``, :func:`is_diarisation_label`) never match. Only people the
    importer (and the person an agent acts for) may see are candidates: users
    they may list (``visible_users_clause``), active, real and not service
    accounts; external participants of the directory they see
    (``external_participant_service.visible_clause``), so a namesake hidden in
    restricted meetings is never matched or hinted at.

Mapping by hand (:meth:`SpeakerService.map`)
    Needs ``manage_meetings`` (the router checks the module, the meeting's
    visibility, 404, and the permission, 403). An agent acting for a person is
    bound by that person (``meeting_access.guard``: 403
    ``on_behalf_of_not_permitted`` when the person lacks the permission; a
    meeting the person may not open is 404 already). The meeting is locked and
    checked again (``recheck_under_lock``). The target is a user (by id or
    login: active, real, no service account, and one the actor and the
    agent's person may list), an
    external participant (by id, one they see), a new external participant by
    name (``ExternalParticipantService.find_or_create``: a visible namesake is
    reused, so two labels mapped to one new name share one person), or nobody.
    The row records how and by whom: ``mapped_by`` ``person`` (no API key) or
    ``agent`` (an API key; a person's own key too), ``mapped_by_id``,
    ``mapped_via_api_key_id`` and ``mapped_on_behalf_of_id`` from the acting
    principal. A restricted meeting that stops naming an external participant
    prunes them like a participant change
    (``ExternalParticipantService.prune_orphans``).

    **A mapping grants nothing.** Meeting visibility counts only user
    participants and the author, so a user mapped as a speaker who is not a
    participant does not open a restricted meeting by that. ``add_participant``
    makes them one explicitly (``MeetingService.add_participant``: notified,
    audited as a participant change).

    Passage text is never touched and no ``passage_revisions`` row is written;
    the audit event ``meeting_speaker_mapped`` records the meeting number, the
    speaker id, the target kind and id and the principal (never the label or a
    name).

Reading
    :meth:`SpeakerService.list_for_reader` returns the labels with passage
    count, first passage and mapping; :func:`speaker_names` resolves the name a
    reader sees for a label (the user's display name when the reader may list
    them, the external participant's name, else the label), for the passage
    list and later readers (quotes, search).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import Select, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.member import Member
from specivo.models.passage import (
    MAPPED_AGENT,
    MAPPED_AUTO,
    MAPPED_PERSON,
    MAPPED_SERIES,
    MeetingSpeaker,
    Passage,
    normalize_label,
)
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.schemas.meeting import ExternalParticipantOut, ParticipantUserOut
from specivo.schemas.speaker import MappedBy, SpeakerMappingIn, SpeakerOut
from specivo.services import acting_principal, domain_events, meeting_participants
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.external_participant_service import (
    ExternalParticipantService,
    lock_guest_changes,
    visible_clause,
)
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.meeting_service import MeetingService, principal_details
from specivo.services.permission_service import Permission, visible_users_clause
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

#: ``("user", id)`` or ``("external", id)``.
PersonKey = meeting_participants.PersonKey

#: Labels a diarisation tool gives: ``SPEAKER_00``, ``Speaker 1``, ``spk-2``, ``Unknown speaker``.
_DIARISATION = re.compile(r"^(?:(?:speaker|spk)[\s_-]*\d+|unknown(?:[\s_-]*speaker)?(?:[\s_-]*\d+)?)$")

#: The series memory: the person each of *speakers* (unmapped, not diarisation labels) was in the series.
SeriesMemory = Callable[[AsyncSession, Meeting, Sequence[MeetingSpeaker]], Awaitable[dict[int, PersonKey]]]
_series_memory: list[SeriesMemory] = []

_externals = ExternalParticipantService()
_meetings = MeetingService()
_audit = SecurityAuditService()


def is_diarisation_label(label: str) -> bool:
    """Whether *label* is a diarisation tool's numbered label, which never names anyone."""
    return _DIARISATION.match(normalize_label(label)) is not None


def register_series_memory(hook: SeriesMemory) -> None:
    """Let the meeting series map labels before any other step (``mapped_by`` ``series``)."""
    if hook not in _series_memory:
        _series_memory.append(hook)


def unregister_series_memory(hook: SeriesMemory) -> None:
    """Remove a hook added with :func:`register_series_memory` (tests)."""
    if hook in _series_memory:
        _series_memory.remove(hook)


@dataclass(frozen=True, slots=True)
class Target:
    """Who a label is mapped to: a user, an external participant, or nobody (both None)."""

    user_id: int | None = None
    external_participant_id: int | None = None

    @property
    def key(self) -> PersonKey | None:
        if self.user_id is not None:
            return ("user", self.user_id)
        if self.external_participant_id is not None:
            return ("external", self.external_participant_id)
        return None

    @property
    def kind(self) -> str:
        return "none" if self.key is None else self.key[0]


@dataclass(frozen=True, slots=True)
class Candidate:
    """Someone a label may name: a user (display name, login) or an external participant (name)."""

    key: PersonKey
    name: str | None
    login: str | None
    participant: bool


def _names(candidates: Iterable[Candidate]) -> list[tuple[str | None, PersonKey]]:
    return [(c.name, c.key) for c in candidates]


def _logins(candidates: Iterable[Candidate]) -> list[tuple[str | None, PersonKey]]:
    return [(c.login, c.key) for c in candidates]


#: One matching step: normalised name -> the people of that name.
Step = dict[str, set[PersonKey]]


def _step(pairs: Iterable[tuple[str | None, PersonKey]]) -> Step:
    step: Step = {}
    for name, key in pairs:
        if name and name.strip():
            step.setdefault(normalize_label(name), set()).add(key)
    return step


def match(label_normalized: str, steps: Sequence[Step]) -> PersonKey | None:
    """The one person the first step that knows the label names; None when nobody or more than one."""
    for step in steps:
        found = step.get(label_normalized)
        if found:
            return next(iter(found)) if len(found) == 1 else None
    return None


def _collapsed(column: ColumnElement[str | None] | Any) -> ColumnElement[str]:
    """*column* lower-cased with its whitespace collapsed: the SQL side of ``normalize_label`` (casefold aside)."""
    return func.lower(func.regexp_replace(func.btrim(column), r"\s+", " ", "g"))


async def _listable[S: Select](session: AsyncSession, viewers: Sequence[User], stmt: S, *conditions: Any) -> S:
    """*stmt* over ``users`` narrowed to active, real people (no service accounts) every one of *viewers* may list."""
    stmt = stmt.where(*conditions, User.status == "active", User.is_service_account.is_(False), real_users_clause())
    for viewer in viewers:
        clause = await visible_users_clause(session, viewer)
        if clause is not None:
            stmt = stmt.where(clause)
    return stmt


def _unknown_user(field: str) -> ValidationError:
    return ValidationError(_("Unknown user"), field=field)


def _unknown_external() -> ValidationError:
    return ValidationError(_("Unknown external participant"), field="external_participant_id")


def _speaker_not_found() -> NotFoundError:
    return NotFoundError(_("Speaker not found"))


def _mapped_by(actor: User) -> str:
    """``agent`` for a call through an API key (a person's own key too), else ``person``."""
    principal = acting_principal.principal_for(actor.id)
    return MAPPED_AGENT if principal is not None and principal.api_key_id is not None else MAPPED_PERSON


class SpeakerService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Automatic matching
    # ------------------------------------------------------------------

    async def auto_match(self, session: AsyncSession, meeting: Meeting, actor: User) -> int:
        """Map the unmapped labels that match one person exactly; how many were mapped. See the module docstring.

        The caller holds the meeting's row lock (the import does).
        """
        pending = await self._unmapped(session, meeting)
        if not pending:
            return 0
        decided = await self._decide(session, meeting, actor, pending)
        for speaker in pending:
            if speaker.id in decided:
                self._set(speaker, *decided[speaker.id])
        await session.flush()
        return len(decided)

    async def _unmapped(self, session: AsyncSession, meeting: Meeting) -> list[MeetingSpeaker]:
        """The speakers nobody mapped yet whose label could name someone (no diarisation labels)."""
        rows = await session.execute(
            select(MeetingSpeaker)
            .where(MeetingSpeaker.meeting_id == meeting.id, MeetingSpeaker.mapped_by.is_(None))
            .order_by(MeetingSpeaker.id)
        )
        return [s for s in rows.scalars() if not is_diarisation_label(s.label)]

    async def _decide(
        self, session: AsyncSession, meeting: Meeting, actor: User, pending: Sequence[MeetingSpeaker]
    ) -> dict[int, tuple[PersonKey, str]]:
        """The person and the way (``series``, ``auto``) of each of *pending* that matches someone."""
        viewers = await meeting_participants.viewers(session, actor)
        remembered = await self._series(session, meeting, pending, viewers)
        decided = {sid: (key, MAPPED_SERIES) for sid, key in remembered.items()}
        rest = [s for s in pending if s.id not in decided]
        if rest:
            steps = await self._steps(session, meeting, viewers, {s.label_normalized for s in rest})
            found = ((s.id, match(s.label_normalized, steps)) for s in rest)
            decided.update({sid: (key, MAPPED_AUTO) for sid, key in found if key is not None})
        return decided

    async def _series(
        self, session: AsyncSession, meeting: Meeting, pending: Sequence[MeetingSpeaker], viewers: Sequence[User]
    ) -> dict[int, PersonKey]:
        """What the series memory hooks say about *pending* (the first hook naming a speaker wins).

        A remembered person counts only when they could be matched now: a user
        the importer may list (active, real, no service account), or an
        external participant of the project they see.
        """
        ids = {s.id for s in pending}
        remembered: dict[int, PersonKey] = {}
        for hook in _series_memory:
            for speaker_id, key in (await hook(session, meeting, pending)).items():
                if speaker_id in ids:
                    remembered.setdefault(speaker_id, key)
        if not remembered:
            return {}
        allowed = await self._allowed(session, meeting, viewers, set(remembered.values()))
        return {sid: key for sid, key in remembered.items() if key in allowed}

    async def _allowed(
        self, session: AsyncSession, meeting: Meeting, viewers: Sequence[User], keys: set[PersonKey]
    ) -> set[PersonKey]:
        user_ids = {pid for kind, pid in keys if kind == "user"}
        external_ids = {pid for kind, pid in keys if kind == "external"}
        allowed: set[PersonKey] = set()
        if user_ids:
            rows = await session.execute(await _listable(session, viewers, select(User.id), User.id.in_(user_ids)))
            allowed |= {("user", uid) for uid in rows.scalars()}
        if external_ids:
            externals = await self._externals(session, meeting, viewers, ExternalParticipant.id.in_(external_ids))
            allowed |= {guest.key for guest in externals}
        return allowed

    def _set(self, speaker: MeetingSpeaker, key: PersonKey, how: str) -> None:
        speaker.user_id = key[1] if key[0] == "user" else None
        speaker.external_participant_id = key[1] if key[0] == "external" else None
        speaker.mapped_by = how
        speaker.mapped_by_id = None
        speaker.mapped_via_api_key_id = None
        speaker.mapped_on_behalf_of_id = None

    async def _steps(
        self, session: AsyncSession, meeting: Meeting, viewers: Sequence[User], names: set[str]
    ) -> list[Step]:
        """The matching steps after the series memory, in order, for the normalised *names* (see the module)."""
        users = await self._candidate_users(session, meeting, viewers, names)
        externals = await self._externals(session, meeting, viewers, func.lower(ExternalParticipant.name).in_(names))
        participants = [u for u in users if u.participant]
        guests = [g for g in externals if g.participant]
        return [
            _step([*_names(participants), *_names(guests)]),
            _step(_logins(participants)),
            _step(_names(users)),
            _step(_logins(users)),
            _step(_names(externals)),
        ]

    async def _candidate_users(
        self, session: AsyncSession, meeting: Meeting, viewers: Sequence[User], names: set[str]
    ) -> list[Candidate]:
        """The meeting's user participants and the project's members who may be matched.

        Only those whose display name or login may be one of *names* (the
        exact comparison is :func:`match`'s), active, real people (not service
        accounts) whom every one of *viewers* may list.
        """
        is_participant = exists(
            select(MeetingParticipant.id).where(
                MeetingParticipant.meeting_id == meeting.id, MeetingParticipant.user_id == User.id
            )
        )
        direct = exists(select(Member.id).where(Member.project_id == meeting.project_id, Member.user_id == User.id))
        via_group = exists(
            select(Member.id)
            .join(UserGroupMember, UserGroupMember.group_id == Member.group_id)
            .where(Member.project_id == meeting.project_id, UserGroupMember.user_id == User.id)
        )
        named = or_(_collapsed(User.display_name).in_(names), func.lower(User.login).in_(names))
        stmt = await _listable(
            session,
            viewers,
            select(User.id, User.login, User.display_name, is_participant),
            or_(is_participant, direct, via_group),
            named,
        )
        rows = await session.execute(stmt.order_by(User.id))
        return [Candidate(("user", uid), name, login, bool(p)) for uid, login, name, p in rows.all()]

    async def _externals(
        self, session: AsyncSession, meeting: Meeting, viewers: Sequence[User], condition: ColumnElement[bool]
    ) -> list[Candidate]:
        """The project's guests matching *condition* (``participant``: of this meeting).

        Only those every one of *viewers* sees; share-locked against a prune,
        after the project's guest lock.
        """
        await lock_guest_changes(session, meeting.project_id)
        is_participant = exists(
            select(MeetingParticipant.id).where(
                MeetingParticipant.meeting_id == meeting.id,
                MeetingParticipant.external_participant_id == ExternalParticipant.id,
            )
        )
        stmt = select(ExternalParticipant.id, ExternalParticipant.name, is_participant).where(
            ExternalParticipant.project_id == meeting.project_id, condition
        )
        for viewer in viewers:
            stmt = stmt.where(await visible_clause(session, viewer))
        rows = await session.execute(
            stmt.order_by(ExternalParticipant.id).with_for_update(key_share=True, of=ExternalParticipant)
        )
        return [Candidate(("external", eid), name, None, bool(p)) for eid, name, p in rows.all()]

    # ------------------------------------------------------------------
    # Mapping by hand
    # ------------------------------------------------------------------

    async def map(
        self, session: AsyncSession, meeting: Meeting, speaker_id: int, data: SpeakerMappingIn, actor: User
    ) -> MeetingSpeaker:
        """Map speaker *speaker_id* of the meeting as *data* says; see the module docstring.

        404 for a speaker of another meeting, 422 for an unknown user or
        external participant.
        """
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        speaker = await session.scalar(
            select(MeetingSpeaker)
            .where(MeetingSpeaker.id == speaker_id, MeetingSpeaker.meeting_id == meeting.id)
            .with_for_update()
        )
        if speaker is None:
            raise _speaker_not_found()
        old_external = speaker.external_participant_id
        if old_external is not None or data.external_participant_id is not None or data.external_name is not None:
            # Before any guest row lock, as every meeting write that touches guests (no deadlock with a prune).
            await lock_guest_changes(session, meeting.project_id)
        target = await self._target(session, meeting, data, actor)
        how = _mapped_by(actor)
        if Target(speaker.user_id, speaker.external_participant_id) != target or speaker.mapped_by != how:
            await self._change(session, meeting, speaker, target, how, actor)
        if data.add_participant and target.key is not None:
            await _meetings.add_participant(session, meeting, target.key, actor)
        return speaker

    async def _change(
        self, session: AsyncSession, meeting: Meeting, speaker: MeetingSpeaker, target: Target, how: str, actor: User
    ) -> None:
        """Store the mapping, prune a guest a restricted meeting no longer names, audit and announce it."""
        old_external = speaker.external_participant_id
        self._record(speaker, target, how, actor)
        await session.flush()
        restricted = meeting.visibility == VISIBILITY_PARTICIPANTS
        if restricted and old_external is not None and old_external != target.external_participant_id:
            await _externals.prune_orphans(session, meeting.project_id, [old_external])
        await self._log(session, meeting, speaker, target, actor)
        await domain_events.speakers_mapped(session, meeting, actor)

    def _record(self, speaker: MeetingSpeaker, target: Target, how: str, actor: User) -> None:
        principal = acting_principal.principal_for(actor.id)
        speaker.user_id = target.user_id
        speaker.external_participant_id = target.external_participant_id
        speaker.mapped_by = how
        speaker.mapped_by_id = actor.id
        speaker.mapped_via_api_key_id = principal.api_key_id if principal else None
        speaker.mapped_on_behalf_of_id = principal.on_behalf_of_id if principal else None

    async def _target(self, session: AsyncSession, meeting: Meeting, data: SpeakerMappingIn, actor: User) -> Target:
        """The person *data* names, checked against what the actor (and the agent's person) may see."""
        viewers = await meeting_participants.viewers(session, actor)
        if data.user_id is not None or data.user_login is not None:
            return Target(user_id=await self._user(session, data, viewers))
        if data.external_participant_id is not None:
            # The actor's view of guests already includes the agent's person (meeting_visibility, rule 5).
            found = await _externals.by_ids(session, meeting.project_id, [data.external_participant_id], actor)
            if data.external_participant_id not in found:
                raise _unknown_external()
            return Target(external_participant_id=data.external_participant_id)
        if data.external_name is not None:
            row = await _externals.find_or_create(session, meeting.project_id, data.external_name, actor, viewers)
            return Target(external_participant_id=row.id)
        return Target()

    async def _user(self, session: AsyncSession, data: SpeakerMappingIn, viewers: Sequence[User]) -> int:
        """The id of the user *data* names, if active, real, no service account, and listable by every viewer.

        One statement whether the user does not exist or may not be named, so
        the answer (422) and its timing tell nothing about which.
        """
        if data.user_id is not None:
            field, condition = "user_id", User.id == data.user_id
        else:
            field, condition = "user_login", func.lower(User.login) == (data.user_login or "").lower()
        user_id = await session.scalar(await _listable(session, viewers, select(User.id), condition))
        if user_id is None:
            raise _unknown_user(field)
        return int(user_id)

    async def _log(
        self, session: AsyncSession, meeting: Meeting, speaker: MeetingSpeaker, target: Target, actor: User
    ) -> None:
        details: dict[str, Any] = {
            "number": meeting.number,
            "speaker_id": speaker.id,
            "target": target.kind,
            "mapped_by": speaker.mapped_by,
        }
        if target.key is not None:
            details["target_id"] = target.key[1]
        details.update(principal_details(actor))
        await _audit.log_event(
            session,
            AuditEvent.MEETING_SPEAKER_MAPPED,
            user_id=actor.id,
            resource_type="meeting",
            resource_id=meeting.id,
            project_id=meeting.project_id,
            details=details,
        )

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def list_for_reader(
        self,
        session: AsyncSession,
        meeting: Meeting,
        reader: User,
        *,
        speaker_id: int | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[SpeakerOut], int]:
        """The meeting's speakers in order of first appearance (unused labels last), and how many there are.

        The caller checked that *reader* may open the meeting. A constant number of queries.
        """
        count = (
            select(func.count(Passage.id))
            .where(Passage.speaker_id == MeetingSpeaker.id)
            .correlate(MeetingSpeaker)
            .scalar_subquery()
        )
        first = (
            select(Passage.number)
            .where(Passage.speaker_id == MeetingSpeaker.id)
            .order_by(Passage.position, Passage.number)
            .limit(1)
            .correlate(MeetingSpeaker)
            .scalar_subquery()
        )
        first_position = (
            select(func.min(Passage.position))
            .where(Passage.speaker_id == MeetingSpeaker.id)
            .correlate(MeetingSpeaker)
            .scalar_subquery()
        )
        where = [MeetingSpeaker.meeting_id == meeting.id]
        if speaker_id is not None:
            where.append(MeetingSpeaker.id == speaker_id)
        total = int(await session.scalar(select(func.count(MeetingSpeaker.id)).where(*where)) or 0)
        stmt = (
            select(MeetingSpeaker, ExternalParticipant, count, first)
            .outerjoin(ExternalParticipant, ExternalParticipant.id == MeetingSpeaker.external_participant_id)
            .where(*where)
            .order_by(first_position.asc().nulls_last(), MeetingSpeaker.id)
            .offset(offset)
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await session.execute(stmt)).all()
        user_ids = {
            uid
            for speaker, *_rest in rows
            for uid in (speaker.user_id, speaker.mapped_by_id, speaker.mapped_on_behalf_of_id)
            if uid is not None
        }
        people = await meeting_participants.people_out(session, reader, user_ids)
        return [
            _speaker_out(speaker, external, int(passages or 0), sample, people)
            for speaker, external, passages, sample in rows
        ], total

    async def get_for_reader(
        self, session: AsyncSession, meeting: Meeting, speaker_id: int, reader: User
    ) -> SpeakerOut:
        """One speaker of the meeting as *reader* sees it; 404 for a speaker of another meeting."""
        items, _total = await self.list_for_reader(session, meeting, reader, speaker_id=speaker_id)
        if not items:
            raise _speaker_not_found()
        return items[0]


def _person(people: dict[int, ParticipantUserOut], user_id: int | None) -> ParticipantUserOut | None:
    return people.get(user_id) if user_id is not None else None


def _name(label: str, user: ParticipantUserOut | None, external_name: str | None) -> str:
    """The user's display name when the reader may list them, the external participant's name, else the label."""
    if user is not None and user.id is not None:
        return user.name
    return external_name or label


def _speaker_out(
    speaker: MeetingSpeaker,
    external: ExternalParticipant | None,
    passages: int,
    sample: int | None,
    people: dict[int, ParticipantUserOut],
) -> SpeakerOut:
    user = _person(people, speaker.user_id)
    return SpeakerOut(
        id=speaker.id,
        label=speaker.label,
        name=_name(speaker.label, user, external.name if external is not None else None),
        passage_count=passages,
        sample_passage_number=sample,
        user=user,
        external=ExternalParticipantOut.model_validate(external) if external is not None else None,
        mapped_by=cast("MappedBy | None", speaker.mapped_by),
        mapped_by_user=_person(people, speaker.mapped_by_id),
        on_behalf_of=_person(people, speaker.mapped_on_behalf_of_id),
        via_api_key=speaker.mapped_via_api_key_id is not None,
        updated_at=speaker.updated_at,
    )


async def speaker_names(
    session: AsyncSession, reader: User, speakers: Iterable[tuple[int, str, int | None, str | None]]
) -> dict[int, str]:
    """The name *reader* sees for each speaker ``(id, label, user id, external name)``; see the module docstring."""
    speakers = list(speakers)
    people = await meeting_participants.people_out(
        session, reader, {uid for _sid, _label, uid, _ext in speakers if uid is not None}
    )
    return {sid: _name(label, _person(people, uid), external) for sid, label, uid, external in speakers}
