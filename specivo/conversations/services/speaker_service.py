"""Speakers of a conversation's transcript (today: a meeting's): who each label is, matched or mapped by hand.

A transcript names its speakers by label ("Alex Kim", ``SPEAKER_01``); each
distinct label is a ``conv.speakers`` row (``transcript_service``). What
depends on the owner (its roster, adding someone to it, pruning external
people, the audit event, the access checks) comes from the conversation's
policy (:mod:`specivo.conversations.policy`). A label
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
    they may list, active, real and not service accounts; external
    participants of the directory they see, so a namesake hidden in
    restricted meetings is never matched or hinted at. Both come from core
    through the ``People`` port (:mod:`specivo.conversations.ports`).

Proposals for a preview (:meth:`SpeakerService.propose`)
    The import dialog shows who each label of a previewed file would be:
    the mapping a label the transcript already has keeps, else what the
    steps above would find for the importer. It only reads (labels not yet
    stored stand in as rows outside the session); the import decides again.

Mapping by hand (:meth:`SpeakerService.map`)
    Every mapping saved by hand is passed on to the listeners registered with
    :func:`register_mapping_listener` (the meeting series remembers it there).
    A listener is asked first, before the owner's row lock, and answers with
    what to do once the mapping is saved (or nothing): so a listener that
    locks a record the owner's writers lock before the owner (a meeting's
    series) takes it in their order, and decides under that lock.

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
    The row records the actor as ``mapped_by_id`` and their kind as ``mapped_by``:
    ``person`` for a signed-in person or their own API key, and ``agent`` for
    an agent key. It keeps the key id separately and records whom the agent
    acted for when that is another person. A restricted meeting that stops naming an external participant
    prunes them like a participant change
    (``ExternalParticipantService.prune_orphans``), after the listeners ran, so
    a guest the series' memory named until then goes too.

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
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import (
    MAPPED_AGENT,
    MAPPED_AUTO,
    MAPPED_PERSON,
    MAPPED_SERIES,
    Passage,
    Speaker,
    normalize_label,
)
from specivo.conversations.policy import EVENT_SPEAKER_MAPPED, ConversationPolicy, TranscriptOwner, policy_for
from specivo.conversations.ports import Candidate, PersonKey
from specivo.conversations.schemas.speaker import (
    MappedBy,
    ProposalHow,
    SpeakerMappingIn,
    SpeakerOut,
    SpeakerProposalOut,
)
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.conversations.schemas.people import ExternalParticipantOut, ParticipantUserOut
    from specivo.models.user import User

__all__ = ["Candidate", "PersonKey", "SpeakerService", "is_diarisation_label", "match", "speaker_names"]

#: Labels a diarisation tool gives: ``SPEAKER_00``, ``Speaker 1``, ``spk-2``, ``Unknown speaker``.
_DIARISATION = re.compile(r"^(?:(?:speaker|spk)[\s_-]*\d+|unknown(?:[\s_-]*speaker)?(?:[\s_-]*\d+)?)$")

#: The series memory: the person each of *speakers* (unmapped, not diarisation labels) was in the series.
SeriesMemory = Callable[[AsyncSession, Conversation, Sequence[Speaker]], Awaitable[dict[int, PersonKey]]]
_series_memory: list[SeriesMemory] = []
#: Told of a hand mapping once it is saved: its label (normalised, then as written) and its person, or None for
#: "nobody".
OnMapped = Callable[[str, str, PersonKey | None], Awaitable[None]]
#: Asked before a hand mapping takes the owner's row lock (it may take locks of its own that come first);
#: answers with what to do once the mapping is saved, or None. The meeting series writes its memory here.
MappingListener = Callable[[AsyncSession, Conversation, "User"], Awaitable[OnMapped | None]]
_mapping_listeners: list[MappingListener] = []


async def _ask_listeners(session: AsyncSession, conversation: Conversation, actor: User) -> list[OnMapped]:
    """What each mapping listener does once the mapping is saved; asked before the owner's row lock.

    A listener may lock what the owner's writers lock before the owner (a meeting's series).
    That runs before the owner's access checks: a write they refuse rolls back and the lock goes with it.
    Core registers its listeners when it loads, so it is loaded first.
    """
    ports.ensure_core()
    answers = [await listener(session, conversation, actor) for listener in _mapping_listeners]
    return [then for then in answers if then is not None]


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


def register_mapping_listener(listener: MappingListener) -> None:
    """Ask *listener* at every hand mapping (``SpeakerService.map``), in its transaction (:data:`MappingListener`)."""
    if listener not in _mapping_listeners:
        _mapping_listeners.append(listener)


def unregister_mapping_listener(listener: MappingListener) -> None:
    """Remove a listener added with :func:`register_mapping_listener` (tests)."""
    if listener in _mapping_listeners:
        _mapping_listeners.remove(listener)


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


def _unknown_user(field: str) -> ValidationError:
    return ValidationError(_("Unknown user"), field=field)


def _unknown_external() -> ValidationError:
    return ValidationError(_("Unknown external participant"), field="external_participant_id")


def _speaker_not_found() -> NotFoundError:
    return NotFoundError(_("Speaker not found"))


def _legacy_own_key(speaker: Speaker) -> bool:
    """Older mappings stored the actor again as the person the key acted for."""
    return speaker.mapped_by_id is not None and speaker.mapped_by_id == speaker.mapped_on_behalf_of_id


def _mapping_author(speaker: Speaker) -> str | None:
    return MAPPED_PERSON if _legacy_own_key(speaker) else speaker.mapped_by


@dataclass(frozen=True, slots=True)
class _MappingProvenance:
    kind: str
    api_key_id: int | None = None
    on_behalf_of_id: int | None = None

    def matches(self, speaker: Speaker) -> bool:
        """A repeated mapping via the same kind of channel keeps the original authorship."""
        return self.kind == _mapping_author(speaker) and (
            (self.api_key_id is None) == (speaker.mapped_via_api_key_id is None)
        )


def _mapping_provenance(actor: User) -> _MappingProvenance:
    principal = ports.access().principal(actor)
    if principal is None or principal.api_key_id is None:
        return _MappingProvenance(MAPPED_PERSON)
    if principal.on_behalf_of_id == actor.id:
        return _MappingProvenance(MAPPED_PERSON, principal.api_key_id)
    return _MappingProvenance(MAPPED_AGENT, principal.api_key_id, principal.on_behalf_of_id)


@dataclass(frozen=True, slots=True)
class _Scope:
    """The conversation being matched, its policy and its owner (the roster comes from the owner)."""

    conversation: Conversation
    policy: ConversationPolicy
    owner: TranscriptOwner


class SpeakerService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Automatic matching
    # ------------------------------------------------------------------

    async def auto_match(
        self,
        session: AsyncSession,
        conversation: Conversation,
        actor: User,
        owner: TranscriptOwner | None = None,
    ) -> int:
        """Map the unmapped labels that match one person exactly; how many were mapped. See the module docstring.

        The caller holds the owner's and the conversation's row locks (the import does, and passes the owner).
        """
        pending = await self._unmapped(session, conversation)
        if not pending:
            return 0
        policy = policy_for(conversation.kind)
        if owner is None:
            owner = await policy.owner(session, conversation)
        scope = _Scope(conversation, policy, owner)
        decided = await self._decide(session, scope, actor, pending)
        # The users mapped to are locked against a concurrent delete; one already gone maps nobody.
        users = {key[1] for key, _how in decided.values() if key[0] == "user"}
        alive = await ports.people().lock_users(session, users)
        decided = {sid: (key, how) for sid, (key, how) in decided.items() if key[0] != "user" or key[1] in alive}
        for speaker in pending:
            if speaker.id in decided:
                self._set(speaker, *decided[speaker.id])
        await session.flush()
        return len(decided)

    async def propose(
        self, session: AsyncSession, conversation: Conversation, actor: User, labels: Sequence[tuple[str, int]]
    ) -> list[SpeakerProposalOut]:
        """Who each ``(label, passage count)`` of a previewed transcript would be after an import; stores nothing.

        A label the transcript already has keeps its mapping when someone made one (``kept``); the
        others go through the steps of :meth:`auto_match` (``series``, ``auto``) as the importer
        *actor*; a label nothing matches is proposed as nobody. Read only, without the owner's lock:
        the import decides again under it.
        """
        wanted = [label for label, _count in labels]
        if not wanted:
            return []
        found = await self._proposed(session, conversation, actor, wanted)
        names = await _names_of_keys(session, actor, {key for key, _how in found.values() if key is not None})
        out = []
        for label, count in labels:
            key, how = found.get(label, (None, None))
            name = names.get(key) if key is not None else None
            out.append(SpeakerProposalOut(label=label, count=count, name=name, how=cast("ProposalHow | None", how)))
        return out

    async def _proposed(
        self, session: AsyncSession, conversation: Conversation, actor: User, wanted: Sequence[str]
    ) -> dict[str, tuple[PersonKey | None, str]]:
        """The person and the way (``kept``, ``series``, ``auto``) of each of *wanted* that has one."""
        rows = await session.scalars(
            select(Speaker).where(Speaker.conversation_id == conversation.id, Speaker.label.in_(wanted))
        )
        kept = {s.label: s for s in rows if s.mapped_by is not None}
        found: dict[str, tuple[PersonKey | None, str]] = {
            label: (Target(s.user_id, s.external_participant_id).key, "kept") for label, s in kept.items()
        }
        # Not added to the session: stand-ins for the rows an import would create, numbered below zero.
        pending = [
            Speaker(id=-(index + 1), label=label, label_normalized=normalize_label(label))
            for index, label in enumerate(wanted)
            if label not in kept and not is_diarisation_label(label)
        ]
        if not pending:
            return found
        policy = policy_for(conversation.kind)
        scope = _Scope(conversation, policy, await policy.owner(session, conversation))
        decided = await self._decide(session, scope, actor, pending)
        found.update({s.label: decided[s.id] for s in pending if s.id in decided})
        return found

    async def _unmapped(self, session: AsyncSession, conversation: Conversation) -> list[Speaker]:
        """The speakers nobody mapped yet whose label could name someone (no diarisation labels)."""
        rows = await session.execute(
            select(Speaker)
            .where(Speaker.conversation_id == conversation.id, Speaker.mapped_by.is_(None))
            .order_by(Speaker.id)
        )
        return [s for s in rows.scalars() if not is_diarisation_label(s.label)]

    async def _decide(
        self, session: AsyncSession, scope: _Scope, actor: User, pending: Sequence[Speaker]
    ) -> dict[int, tuple[PersonKey, str]]:
        """The person and the way (``series``, ``auto``) of each of *pending* that matches someone."""
        viewers = await ports.access().viewers(session, actor)
        remembered = await self._series(session, scope, pending, viewers)
        decided = {sid: (key, MAPPED_SERIES) for sid, key in remembered.items()}
        rest = [s for s in pending if s.id not in decided]
        if rest:
            steps = await self._steps(session, scope, viewers, {s.label_normalized for s in rest})
            found = ((s.id, match(s.label_normalized, steps)) for s in rest)
            decided.update({sid: (key, MAPPED_AUTO) for sid, key in found if key is not None})
        return decided

    async def _series(
        self, session: AsyncSession, scope: _Scope, pending: Sequence[Speaker], viewers: Sequence[User]
    ) -> dict[int, PersonKey]:
        """What the series memory hooks say about *pending* (the first hook naming a speaker wins).

        A remembered person counts only when they could be matched now: a user
        the importer may list (active, real, no service account), or an
        external participant of the project they see.
        """
        ids = {s.id for s in pending}
        remembered: dict[int, PersonKey] = {}
        for hook in _series_memory:
            for speaker_id, key in (await hook(session, scope.conversation, pending)).items():
                if speaker_id in ids:
                    remembered.setdefault(speaker_id, key)
        if not remembered:
            return {}
        allowed = await self._allowed(session, scope, viewers, set(remembered.values()))
        return {sid: key for sid, key in remembered.items() if key in allowed}

    async def _allowed(
        self, session: AsyncSession, scope: _Scope, viewers: Sequence[User], keys: set[PersonKey]
    ) -> set[PersonKey]:
        user_ids = {pid for kind, pid in keys if kind == "user"}
        external_ids = {pid for kind, pid in keys if kind == "external"}
        allowed: set[PersonKey] = set()
        if user_ids:
            allowed |= {("user", uid) for uid in await ports.people().listable_user_ids(session, viewers, user_ids)}
        if external_ids:
            externals = await self._externals(session, scope, viewers, ids=external_ids)
            allowed |= {guest.key for guest in externals}
        return allowed

    def _set(self, speaker: Speaker, key: PersonKey, how: str) -> None:
        speaker.user_id = key[1] if key[0] == "user" else None
        speaker.external_participant_id = key[1] if key[0] == "external" else None
        speaker.mapped_by = how
        speaker.mapped_by_id = None
        speaker.mapped_via_api_key_id = None
        speaker.mapped_on_behalf_of_id = None

    async def _steps(
        self, session: AsyncSession, scope: _Scope, viewers: Sequence[User], names: set[str]
    ) -> list[Step]:
        """The matching steps after the series memory, in order, for the normalised *names* (see the module)."""
        users = await ports.people().user_candidates(
            session,
            scope.conversation.project_id,
            viewers,
            names,
            lambda user_id: scope.policy.roster_user_clause(scope.owner, user_id),
        )
        externals = await self._externals(session, scope, viewers, names=names)
        participants = [u for u in users if u.participant]
        guests = [g for g in externals if g.participant]
        return [
            _step([*_names(participants), *_names(guests)]),
            _step(_logins(participants)),
            _step(_names(users)),
            _step(_logins(users)),
            _step(_names(externals)),
        ]

    async def _externals(
        self,
        session: AsyncSession,
        scope: _Scope,
        viewers: Sequence[User],
        *,
        ids: set[int] | None = None,
        names: set[str] | None = None,
    ) -> list[Candidate]:
        """The project's guests of *ids* or *names* (``participant``: on the owner's roster) every viewer sees."""
        return await ports.people().external_candidates(
            session,
            scope.conversation.project_id,
            viewers,
            lambda external_id: scope.policy.roster_external_clause(scope.owner, external_id),
            ids=ids,
            names=names,
        )

    # ------------------------------------------------------------------
    # Mapping by hand
    # ------------------------------------------------------------------

    async def map(
        self, session: AsyncSession, conversation: Conversation, speaker_id: int, data: SpeakerMappingIn, actor: User
    ) -> Speaker:
        """Map speaker *speaker_id* of the conversation as *data* says; see the module docstring.

        404 for a speaker of another conversation, 422 for an unknown user or
        external participant.
        """
        policy = policy_for(conversation.kind)
        on_mapped = await _ask_listeners(session, conversation, actor)
        owner = await policy.begin_write(session, conversation, actor)
        scope = _Scope(conversation, policy, owner)
        project_id = conversation.project_id
        speaker = await session.scalar(
            select(Speaker)
            .where(Speaker.id == speaker_id, Speaker.conversation_id == conversation.id)
            .with_for_update()
        )
        if speaker is None:
            raise _speaker_not_found()
        old_external = speaker.external_participant_id
        if old_external is not None or data.external_participant_id is not None or data.external_name is not None:
            # Before any guest row lock, as every meeting write that touches guests (no deadlock with a prune).
            await ports.people().lock_external_changes(session, project_id)
        target = await self._target(session, project_id, data, actor)
        provenance = _mapping_provenance(actor)
        if Target(speaker.user_id, speaker.external_participant_id) != target or not provenance.matches(speaker):
            await self._change(session, scope, speaker, target, provenance, actor)
        if data.add_participant and target.key is not None:
            await policy.add_to_roster(session, owner, target.key, actor)
        await self._after_saving(session, scope, speaker, target, old_external, on_mapped)
        return speaker

    async def _after_saving(
        self,
        session: AsyncSession,
        scope: _Scope,
        speaker: Speaker,
        target: Target,
        old_external: int | None,
        on_mapped: Sequence[OnMapped],
    ) -> None:
        """Tell the listeners, then prune the guest the speaker named before if a restricted owner no longer names them.

        In that order: the series' memory may have named the guest until its listener ran.
        """
        for then in on_mapped:
            await then(speaker.label_normalized, speaker.label, target.key)
        if old_external is not None and old_external != target.external_participant_id:
            await scope.policy.prune_external_people(session, scope.owner, [old_external])

    async def _change(
        self,
        session: AsyncSession,
        scope: _Scope,
        speaker: Speaker,
        target: Target,
        provenance: _MappingProvenance,
        actor: User,
    ) -> None:
        """Store the mapping, audit and announce it (the caller prunes a guest it no longer names)."""
        if target.user_id is not None and target.user_id not in await ports.people().lock_users(
            session, [target.user_id]
        ):
            raise _unknown_user("user_id")  # deleted meanwhile; the lock keeps the others
        self._record(speaker, target, provenance, actor)
        await session.flush()
        await self._log(session, scope, speaker, target, actor)
        await scope.policy.announce_speakers(session, scope.owner, actor)

    def _record(self, speaker: Speaker, target: Target, provenance: _MappingProvenance, actor: User) -> None:
        speaker.user_id = target.user_id
        speaker.external_participant_id = target.external_participant_id
        speaker.mapped_by = provenance.kind
        speaker.mapped_by_id = actor.id
        speaker.mapped_via_api_key_id = provenance.api_key_id
        speaker.mapped_on_behalf_of_id = provenance.on_behalf_of_id

    async def _target(self, session: AsyncSession, project_id: int, data: SpeakerMappingIn, actor: User) -> Target:
        """The person *data* names, checked against what the actor (and the agent's person) may see."""
        people = ports.people()
        viewers = await ports.access().viewers(session, actor)
        if data.user_id is not None or data.user_login is not None:
            return Target(user_id=await self._user(session, data, viewers))
        if data.external_participant_id is not None:
            # The actor's view of guests already includes the agent's person (meeting_visibility, rule 5).
            found = await people.externals_by_ids(session, project_id, [data.external_participant_id], actor)
            if data.external_participant_id not in found:
                raise _unknown_external()
            return Target(external_participant_id=data.external_participant_id)
        if data.external_name is not None:
            external_id = await people.find_or_create_external(session, project_id, data.external_name, actor, viewers)
            return Target(external_participant_id=external_id)
        return Target()

    async def _user(self, session: AsyncSession, data: SpeakerMappingIn, viewers: Sequence[User]) -> int:
        """The id of the user *data* names, if active, real, no service account, and listable by every viewer.

        One statement whether the user does not exist or may not be named, so
        the answer (422) and its timing tell nothing about which.
        """
        field = "user_id" if data.user_id is not None else "user_login"
        login = None if data.user_id is not None else (data.user_login or "")
        user_id = await ports.people().find_user(session, viewers, user_id=data.user_id, login=login)
        if user_id is None:
            raise _unknown_user(field)
        return int(user_id)

    async def _log(self, session: AsyncSession, scope: _Scope, speaker: Speaker, target: Target, actor: User) -> None:
        details: dict[str, Any] = {"speaker_id": speaker.id, "target": target.kind, "mapped_by": speaker.mapped_by}
        if target.key is not None:
            details["target_id"] = target.key[1]
        await scope.policy.audit(session, scope.owner, actor, EVENT_SPEAKER_MAPPED, details)

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def list_for_reader(
        self,
        session: AsyncSession,
        conversation: Conversation,
        reader: User,
        *,
        speaker_id: int | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[SpeakerOut], int]:
        """The speakers in order of first appearance (unused labels last), and how many there are.

        The caller checked that *reader* may open the conversation. A constant number of queries.
        """
        of_kind = Passage.kind == conversation.kind
        count = (
            select(func.count(Passage.id))
            .where(of_kind, Passage.speaker_id == Speaker.id)
            .correlate(Speaker)
            .scalar_subquery()
        )
        first = (
            select(Passage.number)
            .where(of_kind, Passage.speaker_id == Speaker.id)
            .order_by(Passage.position, Passage.number)
            .limit(1)
            .correlate(Speaker)
            .scalar_subquery()
        )
        first_position = (
            select(func.min(Passage.position))
            .where(of_kind, Passage.speaker_id == Speaker.id)
            .correlate(Speaker)
            .scalar_subquery()
        )
        where = [Speaker.conversation_id == conversation.id]
        if speaker_id is not None:
            where.append(Speaker.id == speaker_id)
        total = int(await session.scalar(select(func.count(Speaker.id)).where(*where)) or 0)
        stmt = (
            select(Speaker, count, first)
            .where(*where)
            .order_by(first_position.asc().nulls_last(), Speaker.id)
            .offset(offset)
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        rows = (await session.execute(stmt)).all()
        people, actors, externals = await _people_of(
            session, reader, conversation.project_id, [speaker for speaker, *_rest in rows]
        )
        return [
            _speaker_out(speaker, _external(externals, speaker), int(passages or 0), sample, people, actors)
            for speaker, passages, sample in rows
        ], total

    async def get_for_reader(
        self, session: AsyncSession, conversation: Conversation, speaker_id: int, reader: User
    ) -> SpeakerOut:
        """One speaker as *reader* sees it; 404 for a speaker of another conversation."""
        items, _total = await self.list_for_reader(session, conversation, reader, speaker_id=speaker_id)
        if not items:
            raise _speaker_not_found()
        return items[0]


async def _people_of(
    session: AsyncSession, reader: User, project_id: int, speakers: Sequence[Speaker]
) -> tuple[dict[int, ParticipantUserOut], dict[int, ParticipantUserOut], dict[int, ExternalParticipantOut]]:
    """The users *speakers* are (as *reader* sees them), who mapped them, and the external participants.

    Who mapped a label, and for whom, changed the transcript: named as its history names people
    (``People.actors_out``, only to readers inside the project).
    """
    user_ids = {s.user_id for s in speakers if s.user_id is not None}
    actor_ids = {uid for s in speakers for uid in (s.mapped_by_id, s.mapped_on_behalf_of_id) if uid is not None}
    external_ids = {s.external_participant_id for s in speakers if s.external_participant_id is not None}
    people = ports.people()
    return (
        await people.people_out(session, reader, user_ids),
        await people.actors_out(session, reader, project_id, actor_ids),
        await people.externals_out(session, external_ids),
    )


async def _names_of_keys(session: AsyncSession, reader: User, keys: set[PersonKey]) -> dict[PersonKey, str]:
    """The name *reader* sees for each person of *keys* ("Someone" for a user they may not list)."""
    people = ports.people()
    users = await people.people_out(session, reader, {pid for kind, pid in keys if kind == "user"})
    guests = await people.externals_out(session, {pid for kind, pid in keys if kind == "external"})
    names: dict[PersonKey, str] = {("user", uid): person.name for uid, person in users.items()}
    names.update({("external", gid): guest.name for gid, guest in guests.items()})
    return names


def _external(externals: dict[int, ExternalParticipantOut], speaker: Speaker) -> ExternalParticipantOut | None:
    return externals.get(speaker.external_participant_id) if speaker.external_participant_id is not None else None


def _person(people: dict[int, ParticipantUserOut], user_id: int | None) -> ParticipantUserOut | None:
    return people.get(user_id) if user_id is not None else None


def _name(label: str, user: ParticipantUserOut | None, external_name: str | None) -> str:
    """The user's display name when the reader may list them, the external participant's name, else the label."""
    if user is not None and user.id is not None:
        return user.name
    return external_name or label


def _speaker_out(
    speaker: Speaker,
    external: ExternalParticipantOut | None,
    passages: int,
    sample: int | None,
    people: dict[int, ParticipantUserOut],
    actors: dict[int, ParticipantUserOut],
) -> SpeakerOut:
    user = _person(people, speaker.user_id)
    how = _mapping_author(speaker)
    via_api_key = speaker.mapped_via_api_key_id is not None
    return SpeakerOut(
        id=speaker.id,
        label=speaker.label,
        name=_name(speaker.label, user, external.name if external is not None else None),
        passage_count=passages,
        sample_passage_number=sample,
        user=user,
        external=external,
        mapped_by=cast("MappedBy | None", how),
        mapped_by_user=_person(actors, speaker.mapped_by_id),
        on_behalf_of=None if _legacy_own_key(speaker) else _person(actors, speaker.mapped_on_behalf_of_id),
        via_api_key=via_api_key,
        own_key=_legacy_own_key(speaker) or (how == MAPPED_PERSON and via_api_key),
        updated_at=speaker.updated_at,
    )


async def speaker_names(
    session: AsyncSession, reader: User, speakers: Iterable[tuple[int, str, int | None, int | None]]
) -> dict[int, str]:
    """The name *reader* sees for each speaker ``(id, label, user id, external participant id)``; see the module."""
    speakers = list(speakers)
    people = await ports.people().people_out(
        session, reader, {uid for _sid, _label, uid, _ext in speakers if uid is not None}
    )
    externals = await ports.people().externals_out(
        session, {ext for _sid, _label, _uid, ext in speakers if ext is not None}
    )
    return {
        sid: _name(label, _person(people, uid), externals[ext].name if ext in externals else None)
        for sid, label, uid, ext in speakers
    }


async def names_of_speakers(session: AsyncSession, reader: User, speaker_ids: Iterable[int]) -> dict[int, str]:
    """The name *reader* sees for each of *speaker_ids* (the caller checked they may read their conversations)."""
    ids = sorted(set(speaker_ids))
    if not ids:
        return {}
    rows = await session.execute(
        select(Speaker.id, Speaker.label, Speaker.user_id, Speaker.external_participant_id).where(Speaker.id.in_(ids))
    )
    return await speaker_names(session, reader, [(sid, label, uid, ext) for sid, label, uid, ext in rows])
