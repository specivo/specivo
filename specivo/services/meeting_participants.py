"""The participants of a meeting: resolving what a request names, replacing the list, and reading it back.

A request names a participant as a user (by id), an external participant of
the project (by id) or a person by name (an external participant, found
ignoring case or created). A user must be active and one the actor may list
(``visible_users_clause``); a guest must be one the actor (and an agent's
person) may see. A replace may also name a current participant of the
meeting or series who could not be added: an inactive user every viewer may
list (a read names them) or a guest they cannot see (a read shows its id).
Naming them keeps their row, with the role sent; leaving them out removes
them. Any other id is refused with the same 422, so the list cannot be used
to probe for accounts and never adds such a person. Naming one person twice
keeps the first entry.

Replacing keeps the rows of people who stay (their role may change), deletes
the others and inserts the new ones with the actor's provenance. A user the
actor, or an agent's person, may not list stays too: a read shows them as
"Someone" without an id, so no request can name them, and leaving them out
does not mean "remove" (:func:`plan`). Rows outlive the user's membership:
being a participant grants nothing without ``view_meetings`` in the project
(``meeting_visibility``).

Reading names users the same way: a user is named only when the reader, and
the person an agent acts for, may both list them (:func:`people_out`);
anyone else is "Someone". Who did something in the project (a transcript's
history, who asked the speech service) is named only to readers inside the
project as well (:func:`actors_out`); others read "a project member", or "an
agent" for a service account.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol, cast

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.user import User
from specivo.schemas.meeting import (
    ExternalParticipantOut,
    ParticipantIn,
    ParticipantOut,
    ParticipantRole,
    ParticipantUserOut,
)
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.external_participant_service import ExternalParticipantService, lock_guest_changes
from specivo.services.nameable_users import (
    listable_by_viewers,
    names_members,
    usable_by_viewers,
    usable_users,
    viewers,
)
from specivo.services.provenance import stamp
from specivo.services.user_listing import visible_users_clause

_externals = ExternalParticipantService()

#: ``("user", id)`` or ``("external", id)``: one person of a meeting.
PersonKey = conversations.PersonKey


@dataclass(frozen=True, slots=True)
class Wanted:
    """One resolved participant of a request."""

    key: PersonKey
    role: str


@dataclass(frozen=True, slots=True)
class Replaced:
    """What replacing the list changed: the user ids added and removed, and the external people removed."""

    added_user_ids: tuple[int, ...]
    removed_user_ids: tuple[int, ...]
    removed_external_ids: tuple[int, ...]
    changed: bool

    @classmethod
    def of(
        cls, gone: Sequence[MeetingParticipant], new: Sequence[Wanted], recast: Sequence[tuple[MeetingParticipant, str]]
    ) -> Replaced:
        return cls(
            added_user_ids=tuple(item.key[1] for item in new if item.key[0] == "user"),
            removed_user_ids=tuple(row.user_id for row in gone if row.user_id is not None),
            removed_external_ids=tuple(
                row.external_participant_id for row in gone if row.external_participant_id is not None
            ),
            changed=bool(gone or new or recast),
        )


def _unknown(kind: str) -> ValidationError:
    if kind == "user":
        return ValidationError(_("Unknown user in the participants"), field="participants")
    return ValidationError(_("Unknown external participant in the participants"), field="participants")


async def _logins_listable(
    session: AsyncSession, viewer: User, logins: list[str], known: Collection[int]
) -> dict[str, int]:
    """Lower-cased login to id, for the users among *logins* that *viewer* may list: usable, or in *known*.

    The rule of the id path (:func:`_nameable_user_ids`): a new participant is
    an active real user (:func:`usable_users`); a current one (in *known*) is
    matched as a read names them (:func:`listable_by_viewers`), whatever their
    status or kind of account, so a read sent back is accepted.
    """
    usable = and_(User.status == "active", real_users_clause())
    stmt = select(func.lower(User.login), User.id).where(
        func.lower(User.login).in_(logins), or_(usable, User.id.in_(known)) if known else usable
    )
    clause = await visible_users_clause(session, viewer)
    if clause is not None:
        stmt = stmt.where(clause)
    return {login: int(uid) for login, uid in (await session.execute(stmt)).all()}


def _normalised_logins(logins: Sequence[str]) -> list[str]:
    """*logins* lower-cased and stripped, blanks and repeats dropped, in order."""
    return list(dict.fromkeys(login.strip().lower() for login in logins if login.strip()))


async def user_ids_by_login(
    session: AsyncSession, actor: User, logins: Sequence[str], known: Collection[int] = ()
) -> list[int]:
    """The ids of the users *logins* name (ignoring case), in order; 422 unless each is usable.

    Usable as for an id (:func:`usable_users`): an active real user whom the
    actor, and an agent's person, may list; any user they may list when
    *known* (the current participants' user ids) holds them. One statement per
    viewer, the same whether a login does not exist or may not be named.
    """
    wanted = _normalised_logins(logins)
    if not wanted:
        return []
    found = dict.fromkeys(wanted, 0)
    for viewer in await viewers(session, actor):
        listable = await _logins_listable(session, viewer, wanted, known)
        found = {login: uid for login, uid in listable.items() if login in found}
    missing = [login for login in wanted if login not in found]
    if missing:
        # Only the logins the caller sent are named, whichever reason left them out.
        raise ValidationError(
            _("Unknown user in the participants: %(logins)s") % {"logins": ", ".join(missing)}, field="participants"
        )
    return [found[login] for login in wanted]


async def still_nameable(
    session: AsyncSession, project_id: int, keys: Sequence[PersonKey], actor: User
) -> set[PersonKey]:
    """The people among *keys* the actor (and an agent's person) may still name as participants.

    Users active and listable by every viewer, guests of the project every
    viewer sees. Takes the project's guest lock first when there are guests,
    so a prune cannot take one away before the caller inserts its rows.
    """
    user_ids = {pid for kind, pid in keys if kind == "user"}
    guest_ids = [pid for kind, pid in keys if kind == "external"]
    if guest_ids:
        await lock_guest_changes(session, project_id)
    allowed = set(keys)
    for viewer in await viewers(session, actor):
        users = await usable_users(session, viewer, user_ids)
        guests = await _externals.by_ids(session, project_id, guest_ids, viewer) if guest_ids else []
        allowed &= {("user", uid) for uid in users} | {("external", gid) for gid in guests}
    return allowed


def _ids_of(kind: str, keys: Iterable[PersonKey]) -> set[int]:
    return {pid for k, pid in keys if k == kind}


async def _nameable_user_ids(session: AsyncSession, actor: User, user_ids: set[int], known: set[int]) -> set[int]:
    """The ids among *user_ids* a request may name.

    Usable by every viewer (:func:`usable_users`: active, real), or a current
    participant (in *known*) every viewer may list (:func:`listable_by_viewers`,
    the read's rule: an inactive user, say, whom a read names). The login path
    applies the same rule (:func:`_logins_listable`).
    """
    allowed = await usable_by_viewers(session, actor, user_ids)
    kept = (user_ids & known) - allowed
    if kept:
        allowed |= (await listable_by_viewers(session, actor, kept)).keys()
    return allowed


async def _check_ids(
    session: AsyncSession,
    project_id: int,
    entries: Sequence[ParticipantIn],
    actor: User,
    current: Collection[PersonKey],
) -> None:
    """422 unless every user id may be named and every external id is a guest of the project the viewers see.

    *current* are the participants already there: an inactive user among them
    whom every viewer may list, and any guest among them, may be named too
    (see the module docstring). Same code and message whatever the reason.
    """
    user_ids = {e.user_id for e in entries if e.user_id is not None}
    if user_ids - await _nameable_user_ids(session, actor, user_ids, _ids_of("user", current)):
        raise _unknown("user")
    known_guests = _ids_of("external", current)
    external_ids = [eid for e in entries if (eid := e.external_participant_id) is not None and eid not in known_guests]
    for viewer in await viewers(session, actor):
        if set(external_ids) - set(await _externals.by_ids(session, project_id, external_ids, viewer)):
            raise _unknown("external")


async def _key_for(
    session: AsyncSession, project_id: int, entry: ParticipantIn, actor: User, known_guests: Collection[int]
) -> PersonKey:
    if entry.user_id is not None:
        return ("user", entry.user_id)
    if entry.external_participant_id is not None:
        return ("external", entry.external_participant_id)
    seen_by = await viewers(session, actor)
    row = await _externals.find_or_create(
        session, project_id, entry.external_name or "", actor, seen_by, known=known_guests
    )
    return ("external", row.id)


async def resolve(
    session: AsyncSession,
    project_id: int,
    entries: Sequence[ParticipantIn],
    actor: User,
    current: Collection[PersonKey] = (),
) -> list[Wanted]:
    """The people *entries* name, in order, the first entry of each person kept; 422 for an unknown id.

    *current* are the meeting's or series' participants, read under its row
    lock (none for a new one): the request may name them as a read showed
    them (:func:`_check_ids`), a guest by name too.
    """
    if any(e.user_id is None for e in entries):
        await lock_guest_changes(session, project_id)
    await _check_ids(session, project_id, entries, actor, current)
    known_guests = _ids_of("external", current)
    wanted: dict[PersonKey, Wanted] = {}
    for entry in entries:
        key = await _key_for(session, project_id, entry, actor, known_guests)
        wanted.setdefault(key, Wanted(key, entry.role))
    return list(wanted.values())


class PersonRow(Protocol):
    """A row naming one person (a meeting's or a series' participant), with a role."""

    user_id: int | None
    external_participant_id: int | None
    role: str


def key_of(row: PersonRow) -> PersonKey:
    """``("user", id)`` or ``("external", id)`` of *row*."""
    if row.user_id is not None:
        return ("user", row.user_id)
    return ("external", int(row.external_participant_id or 0))


def _new_row(meeting: Meeting, item: Wanted, actor: User) -> MeetingParticipant:
    kind, person_id = item.key
    return MeetingParticipant(
        meeting_id=meeting.id,
        user_id=person_id if kind == "user" else None,
        external_participant_id=person_id if kind == "external" else None,
        role=item.role,
        **stamp(actor).columns(),
    )


async def unnameable(session: AsyncSession, actor: User, keys: Iterable[PersonKey]) -> set[PersonKey]:
    """The users among *keys* that the actor, or the person an agent acts for, may not list.

    The same rule as a read (:func:`listable_by_viewers`): a read shows them
    as "Someone" without an id, so a request cannot name them.
    """
    user_ids = {pid for kind, pid in keys if kind == "user"}
    listed = await listable_by_viewers(session, actor, user_ids)
    return {("user", uid) for uid in user_ids - listed.keys()}


async def plan[R: PersonRow](
    session: AsyncSession, actor: User, current: dict[PersonKey, R], wanted: Sequence[Wanted]
) -> tuple[list[R], list[Wanted], list[tuple[R, str]]]:
    """The rows to delete, the people to add and the rows whose role changes, for *wanted* replacing *current*.

    The rows of users the actor may not name (:func:`unnameable`) are kept
    as they are: the request could not list them.
    """
    named = {w.key for w in wanted}
    keep = named | await unnameable(session, actor, current.keys() - named)
    gone = [row for key, row in current.items() if key not in keep]
    new = [w for w in wanted if w.key not in current]
    recast = [(current[w.key], w.role) for w in wanted if w.key in current and current[w.key].role != w.role]
    return gone, new, recast


async def replace(session: AsyncSession, meeting: Meeting, wanted: Sequence[Wanted], actor: User) -> Replaced:
    """Make *wanted* the meeting's participants; see the module docstring."""
    rows = await session.execute(select(MeetingParticipant).where(MeetingParticipant.meeting_id == meeting.id))
    gone, new, recast = await plan(session, actor, {key_of(row): row for row in rows.scalars()}, wanted)
    if gone:
        await session.execute(delete(MeetingParticipant).where(MeetingParticipant.id.in_([row.id for row in gone])))
    session.add_all(_new_row(meeting, item, actor) for item in new)
    for row, role in recast:
        row.role = role
    await session.flush()
    return Replaced.of(gone, new, recast)


async def add(session: AsyncSession, meeting: Meeting, key: PersonKey, actor: User) -> bool:
    """Add *key* as an attendee of the meeting unless it is a participant already; whether a row was added."""
    kind, person_id = key
    column = MeetingParticipant.user_id if kind == "user" else MeetingParticipant.external_participant_id
    found = await session.scalar(
        select(MeetingParticipant.id).where(MeetingParticipant.meeting_id == meeting.id, column == person_id)
    )
    if found is not None:
        return False
    session.add(_new_row(meeting, Wanted(key, "attendee"), actor))
    await session.flush()
    return True


async def external_ids_of(session: AsyncSession, meeting_id: int) -> list[int]:
    """The ids of the external people the meeting names: its participants and its mapped speakers."""
    rows = await session.scalars(
        select(MeetingParticipant.external_participant_id).where(
            MeetingParticipant.meeting_id == meeting_id, MeetingParticipant.external_participant_id.is_not(None)
        )
    )
    ids = {eid for eid in rows if eid is not None}
    conversation_id = await session.scalar(select(Meeting.conversation_id).where(Meeting.id == meeting_id))
    if conversation_id is not None:
        ids |= await conversations.mapped_external_ids(session, conversation_id)
    return sorted(ids)


async def keys_of_meeting(session: AsyncSession, meeting_id: int) -> set[PersonKey]:
    """The people of the meeting's participant rows."""
    rows = await session.scalars(select(MeetingParticipant).where(MeetingParticipant.meeting_id == meeting_id))
    return {key_of(row) for row in rows}


async def user_ids_of(session: AsyncSession, meeting_id: int) -> list[int]:
    """The ids of the meeting's user participants."""
    rows = await session.execute(
        select(MeetingParticipant.user_id).where(
            MeetingParticipant.meeting_id == meeting_id, MeetingParticipant.user_id.is_not(None)
        )
    )
    return [uid for uid in rows.scalars() if uid is not None]


async def people_out(session: AsyncSession, reader: User, user_ids: set[int]) -> dict[int, ParticipantUserOut]:
    """How *reader* sees each of *user_ids*: named when every viewer may list the user, else "Someone" without an id.

    The viewers are the reader and, for an agent, the person it acts for
    (:func:`viewers`), so an agent never names a user its person could not list.
    """
    if not user_ids:
        return {}
    listed = await listable_by_viewers(session, reader, user_ids)
    someone = _("Someone")
    return {
        uid: (_named_person(listed[uid]) if uid in listed else ParticipantUserOut(id=None, login=None, name=someone))
        for uid in user_ids
    }


def _named_person(user: User) -> ParticipantUserOut:
    return ParticipantUserOut(id=user.id, login=user.login, name=user.display_name or user.login)


async def actors_out(
    session: AsyncSession,
    reader: User,
    project_id: int,
    user_ids: set[int],
    *,
    allow_public: bool = False,
    include_unlistable: bool = True,
) -> dict[int, ParticipantUserOut]:
    """Who did something in the project, as *reader* sees them.

    With *allow_public*, public projects also use :func:`people_out` for readers
    outside the project.

    A reader outside the project (``nameable_users.names_members``) gets no
    id, login or name: "a project member", or "an agent" for a service
    account, for a user the reader may list (as a member would), else
    "Someone", as :func:`people_out` says it. Callers with their own fallback
    text may omit unlistable users by setting *include_unlistable* to false.
    """
    if not user_ids:
        return {}
    named = await names_members(session, project_id, reader, allow_public=allow_public)
    listed = await listable_by_viewers(session, reader, user_ids)
    actors = {
        uid: _named_person(user) if named else ParticipantUserOut(id=None, login=None, name=_role_of(user))
        for uid, user in listed.items()
    }
    if include_unlistable:
        actors.update(
            {uid: ParticipantUserOut(id=None, login=None, name=_("Someone")) for uid in user_ids - listed.keys()}
        )
    return actors


async def actor_roles(session: AsyncSession, reader: User, user_ids: set[int]) -> dict[int, str]:
    """Neutral actor labels for provenance shown outside the project."""
    listed = await listable_by_viewers(session, reader, user_ids)
    return {uid: _role_of(listed.get(uid)) for uid in user_ids}


def _role_of(user: User | None) -> str:
    """The neutral name of *user* for a reader outside the project; None: one the reader may not list, or gone."""
    if user is None:
        return _("Someone")
    return _("an agent") if user.is_service_account else _("a project member")


async def participants_out(
    session: AsyncSession, reader: User, meeting_ids: Sequence[int], extra_user_ids: set[int] | None = None
) -> tuple[dict[int, list[ParticipantOut]], dict[int, ParticipantUserOut]]:
    """The participants of each meeting as *reader* sees them, and the people of *extra_user_ids* (authors).

    A constant number of queries for any number of meetings.
    """
    if not meeting_ids:
        return {}, await people_out(session, reader, extra_user_ids or set())
    rows = list(
        (
            await session.execute(
                select(MeetingParticipant, ExternalParticipant)
                .outerjoin(ExternalParticipant, ExternalParticipant.id == MeetingParticipant.external_participant_id)
                .where(MeetingParticipant.meeting_id.in_(set(meeting_ids)))
                .order_by(MeetingParticipant.meeting_id, MeetingParticipant.id)
            )
        ).all()
    )
    user_ids = {row.user_id for row, _ext in rows if row.user_id is not None} | (extra_user_ids or set())
    people = await people_out(session, reader, user_ids)
    out: dict[int, list[ParticipantOut]] = {mid: [] for mid in meeting_ids}
    for row, external in rows:
        out[row.meeting_id].append(
            ParticipantOut(
                id=row.id,
                role=cast("ParticipantRole", row.role),
                user=people.get(row.user_id) if row.user_id is not None else None,
                external=ExternalParticipantOut.model_validate(external) if external is not None else None,
            )
        )
    return out, people
