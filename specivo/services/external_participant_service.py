"""External participants: named people without an account, kept per project and reused by name.

A name is matched ignoring case, so "alex kim" on the next meeting finds the
"Alex Kim" of the last one, but only among the people the actor (and the
person an agent acts for) may see. A namesake used only in meetings they
cannot open is never reused: a separate person is created, so nothing tells
them the other exists. Names are therefore unique among the people one
reader sees, not in SQL; writes of a name are serialised with an advisory
lock. They are records about people, never principals: nothing grants
them access. Rows carry provenance (who created them, through which key, on
whose behalf). The callers check permissions (``meeting_access``).

Who sees whom: a person in no meeting, or in at least one meeting the
reader may open (:func:`visible_clause`; lists, search, reads, and the ids a
participant list may name). A person is "in" a meeting as its participant or
as the person a speaker of its transcript is mapped to; a meeting series
counts like a meeting for its default participants, under the series' own
visibility; a person only its speaker memory names is in use (kept, not
editable by someone who may not open the series) but shown by no series. A chat
one of whose speakers is mapped to the person counts like a meeting. Changing or deleting
a person also needs every meeting they are in to be one the actor may open
(:func:`editable_clause`); anything else is 404, like the meetings themselves.

A person who only ever appeared in restricted meetings must not become
"in no meeting", and so visible to everyone, when the last of those meetings
goes: :meth:`ExternalParticipantService.prune_orphans` deletes them when a
restricted meeting is deleted or drops them from its participants, unless
another meeting still names them.

A person may belong to a client of the project. It is shown with the person in
the directory only (:func:`directory_out`), to readers who may see the
project's clients (``client_access``).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from sqlalchemy import ARRAY, Select, Text, and_, delete, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesParticipant, MeetingSeriesSpeaker
from specivo.models.user import User
from specivo.schemas.meeting import (
    ClientRefOut,
    ExternalParticipantCreate,
    ExternalParticipantOut,
    ExternalParticipantUpdate,
    ExternalPersonOut,
)
from specivo.services import client_access
from specivo.services.meeting_series_access import visible_series_clause
from specivo.services.meeting_visibility import visible_meetings_clause
from specivo.services.permission_service import Permission, check_module_permission
from specivo.services.provenance import stamp

#: The most rows one autocomplete answer lists.
SEARCH_LIMIT_MAX = 100


def _normal(name: str) -> str:
    return " ".join(name.split())


def _name_key(project_id: int, name: ColumnElement[str] | str) -> ColumnElement[int]:
    """The advisory lock key of *name* in the project, folded with SQL lower(), the function the name match uses."""
    return func.hashtextextended(func.concat(f"external_participant:{project_id}:", func.lower(name)), 0)


async def _lock_name(session: AsyncSession, project_id: int, name: str) -> None:
    """Serialise writes of one name in one project until the transaction ends (names are not unique in SQL)."""
    await session.execute(select(func.pg_advisory_xact_lock(_name_key(project_id, name))))


async def _lock_names(session: AsyncSession, project_id: int, names: Sequence[str]) -> None:
    """:func:`_lock_name` for each of *names*, in the order of their keys, in one statement.

    Two transactions locking overlapping sets of names take them in the same
    order, so they queue instead of deadlocking. PostgreSQL evaluates a
    volatile function of the select list after the ORDER BY, so the locks are
    taken in key order. Re-entrant: a name locked again later in the
    transaction (``update``) does not wait.
    """
    given = func.unnest(literal(list(names), ARRAY(Text))).table_valued("name").alias("given")
    keys = select(_name_key(project_id, given.c.name).label("key")).distinct().subquery()
    await session.execute(select(func.pg_advisory_xact_lock(keys.c.key)).select_from(keys).order_by(keys.c.key))


async def lock_guest_changes(session: AsyncSession, project_id: int) -> None:
    """Serialise, per project, the meeting writes that lock external people rows, until the transaction ends.

    Taken before any such row lock (``by_ids``, ``find_or_create`` through a
    participant list, :meth:`ExternalParticipantService.prune_orphans`), so
    two of them that add and prune each other's people queue instead of
    deadlocking. Re-entrant within a transaction.
    """
    key = f"external_participants:{project_id}"
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


def key_share_locked[*Ts](stmt: Select[*Ts]) -> Select[*Ts]:
    """*stmt* taking ``FOR KEY SHARE`` on the external people rows it reads, until the transaction ends.

    The lock a request takes on the people it names: a prune (``FOR UPDATE``,
    then ``DELETE``) and a rename or edit (:meth:`ExternalParticipantService.change`,
    ``FOR UPDATE``) wait for this transaction, while other requests naming
    the same people, and the key checks of the participant rows inserted, do
    not. It is the lock those inserts take anyway, held from the check on.
    """
    return stmt.with_for_update(read=True, key_share=True, of=ExternalParticipant)


async def _require_client(
    session: AsyncSession, project_id: int, client_id: int, actor: User, current: int | None = None
) -> None:
    if not await client_access.may_choose(session, actor, project_id, client_id, current):
        raise ValidationError(_("This is not a client of the project"), field="client_id")


def _name_taken(field: str = "name") -> AppError:
    return AppError(
        code="name_exists",
        message=_("An external participant with this name already exists in the project."),
        status_code=409,
        field=field,
    )


def _uses(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
    """Whether the person is in a meeting matching *conditions*: a participant, or a speaker of its transcript."""
    return or_(
        exists(
            select(MeetingParticipant.id)
            .join(Meeting, Meeting.id == MeetingParticipant.meeting_id)
            .where(MeetingParticipant.external_participant_id == ExternalParticipant.id, *conditions)
        ),
        # The transcripts' speakers are in schema ``conv``: an allowed cross-schema join. Never correlated
        # to an enclosing ``meetings``: these are the meetings that name the person.
        conversations.speakers_naming(
            ExternalParticipant.id, select(Meeting.conversation_id).where(*conditions).correlate(None)
        ),
    )


def _series_participant(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
    """Whether the person is a default participant of a meeting series matching *conditions*."""
    return exists(
        select(MeetingSeriesParticipant.id)
        .join(MeetingSeries, MeetingSeries.id == MeetingSeriesParticipant.series_id)
        .where(MeetingSeriesParticipant.external_participant_id == ExternalParticipant.id, *conditions)
    )


def _series_memory(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
    """Whether the speaker memory of a meeting series matching *conditions* names the person."""
    return exists(
        select(MeetingSeriesSpeaker.id)
        .join(MeetingSeries, MeetingSeries.id == MeetingSeriesSpeaker.series_id)
        .where(MeetingSeriesSpeaker.external_participant_id == ExternalParticipant.id, *conditions)
    )


def _series_uses(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
    """Whether a meeting series matching *conditions* names the person: a participant, or its speaker memory."""
    return or_(_series_participant(*conditions), _series_memory(*conditions))


def _in_use() -> ColumnElement[bool]:
    """Whether any meeting, meeting series or chat names the person."""
    return or_(_uses(), _series_uses(), conversations.chat_speakers_naming(ExternalParticipant.id))


async def visible_clause(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """The people *reader* may see: named nowhere, or in a meeting, a chat or as a series participant they may open.

    Someone listed only in meetings, chats or series the reader may not open would
    tell them who takes part in those, so they are left out like them. A
    series' speaker memory hides a person but never shows one: the label was
    mapped in a meeting that may be more restricted than the series, and the
    meeting's own rule decides who sees that mapping.
    """
    return or_(
        ~_in_use(),
        _uses(await visible_meetings_clause(session, reader)),
        _series_participant(await visible_series_clause(session, reader)),
        conversations.chat_speakers_naming(ExternalParticipant.id, await _open_chats(session, reader)),
    )


async def editable_clause(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """The people *reader* may change: in no meeting, chat or series (participant or memory) they may not open."""
    return and_(
        ~_uses(~await visible_meetings_clause(session, reader)),
        ~_series_uses(~await visible_series_clause(session, reader)),
        ~conversations.chat_speakers_naming(ExternalParticipant.id, ~await _open_chats(session, reader)),
    )


async def _open_chats(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """The chats and mail conversations *reader* may open."""
    return await conversations.visible_conversations_clause(
        session, reader, kinds=(conversations.KIND_CHAT, conversations.KIND_EMAIL)
    )


async def directory_out(
    session: AsyncSession, project_id: int, rows: Sequence[ExternalParticipant], reader: User
) -> list[ExternalPersonOut]:
    """*rows*, people of the project *reader* may see, with their clients if *reader* may see those."""
    clients: dict[int, ClientRefOut] = {}
    if await check_module_permission(session, reader, project_id, Permission.VIEW_ISSUES):
        named = {row.client_id for row in rows if row.client_id is not None}
        clients = await client_access.client_refs(session, project_id, named)
    return [
        ExternalPersonOut(
            **ExternalParticipantOut.model_validate(row).model_dump(),
            client=clients.get(row.client_id) if row.client_id is not None else None,
        )
        for row in rows
    ]


class ExternalParticipantService:
    """Create, find, list, edit and delete the external participants of a project."""

    async def list_for_project(
        self, session: AsyncSession, project_id: int, reader: User, q: str | None, offset: int, limit: int
    ) -> tuple[list[ExternalParticipant], int]:
        """A page of the project's external participants *reader* may see, by name; *q* matches any part, any case."""
        stmt = select(ExternalParticipant).where(
            ExternalParticipant.project_id == project_id, await visible_clause(session, reader)
        )
        if q and q.strip():
            pattern = "%" + q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            stmt = stmt.where(func.lower(ExternalParticipant.name).like(pattern, escape="\\"))
        total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = await session.execute(
            stmt.order_by(func.lower(ExternalParticipant.name), ExternalParticipant.id).offset(offset).limit(limit)
        )
        return list(rows.scalars()), int(total)

    async def get(
        self,
        session: AsyncSession,
        project_id: int,
        participant_id: int,
        reader: User,
        *,
        to_change: bool = False,
    ) -> ExternalParticipant:
        """The person if *reader* may see them (with *to_change*: may open every meeting they are in); else 404.

        With *to_change* the row is locked before the check, so a person added
        to a meeting the reader may not open meanwhile is refused, not changed.
        A change goes through :meth:`change`, which takes the locks that must
        come before the row lock.
        """
        if to_change:
            # Lock first, then check in a new statement: a meeting that named the person meanwhile is seen.
            await session.execute(
                select(ExternalParticipant.id)
                .where(ExternalParticipant.id == participant_id, ExternalParticipant.project_id == project_id)
                .with_for_update()
            )
        clause = await (editable_clause if to_change else visible_clause)(session, reader)
        row = await session.scalar(
            select(ExternalParticipant).where(
                ExternalParticipant.id == participant_id, ExternalParticipant.project_id == project_id, clause
            )
        )
        if row is None:
            raise NotFoundError(_("External participant not found"))
        return row

    async def by_ids(
        self, session: AsyncSession, project_id: int, ids: Sequence[int], reader: User
    ) -> dict[int, ExternalParticipant]:
        """The people of *ids* in the project that *reader* may see.

        The rows are key-share-locked until the transaction ends
        (:func:`key_share_locked`), so a concurrent :meth:`prune_orphans`
        waits for this transaction (and then sees the
        meeting it adds them to), or has deleted them already (then they are
        unknown here). Callers in a meeting write take
        :func:`lock_guest_changes` first, so this cannot deadlock with a prune.
        """
        if not ids:
            return {}
        rows = await session.execute(
            key_share_locked(
                select(ExternalParticipant).where(
                    ExternalParticipant.project_id == project_id,
                    ExternalParticipant.id.in_(set(ids)),
                    await visible_clause(session, reader),
                )
            )
        )
        return {row.id: row for row in rows.scalars()}

    async def find_visible_by_name(
        self,
        session: AsyncSession,
        project_id: int,
        name: str,
        viewers: Sequence[User],
        *,
        other_than: int | None = None,
    ) -> ExternalParticipant | None:
        """The project's person called *name* (any case) whom every one of *viewers* may see; the oldest first."""
        stmt = select(ExternalParticipant).where(
            ExternalParticipant.project_id == project_id,
            func.lower(ExternalParticipant.name) == _normal(name).lower(),
        )
        for viewer in viewers:
            stmt = stmt.where(await visible_clause(session, viewer))
        if other_than is not None:
            stmt = stmt.where(ExternalParticipant.id != other_than)
        return await session.scalar(key_share_locked(stmt.order_by(ExternalParticipant.id).limit(1)))

    async def _known_by_name(
        self, session: AsyncSession, project_id: int, name: str, known: Collection[int]
    ) -> ExternalParticipant | None:
        """The oldest of *known* in the project called *name* (any case), key-share-locked as in :meth:`by_ids`."""
        if not known:
            return None
        return await session.scalar(
            key_share_locked(
                select(ExternalParticipant)
                .where(
                    ExternalParticipant.project_id == project_id,
                    ExternalParticipant.id.in_(set(known)),
                    func.lower(ExternalParticipant.name) == name.lower(),
                )
                .order_by(ExternalParticipant.id)
                .limit(1)
            )
        )

    async def find_or_create(
        self,
        session: AsyncSession,
        project_id: int,
        name: str,
        actor: User,
        viewers: Sequence[User] = (),
        *,
        known: Collection[int] = (),
    ) -> ExternalParticipant:
        """The person called *name* (any case) whom the actor and *viewers* may see, created when there is none.

        Among *known* (the guests already participants of the meeting or
        series being changed, whose names a read shows) the name is matched
        first, seen or not. A namesake they may not see (someone only in
        meetings they cannot open) is never reused, changed or hinted at: a
        new person is created beside them, exactly as for a name nobody has.
        Names are serialised per project, so two requests naming a new person
        at once end with one.
        """
        name = _normal(name)
        await _lock_name(session, project_id, name)
        found = await self._known_by_name(session, project_id, name, known)
        if found is None:
            found = await self.find_visible_by_name(session, project_id, name, viewers or (actor,))
        if found is not None:
            return found
        row = ExternalParticipant(project_id=project_id, name=name, **stamp(actor).columns())
        session.add(row)
        await session.flush()
        return row

    async def create(
        self, session: AsyncSession, project_id: int, data: ExternalParticipantCreate, actor: User
    ) -> ExternalParticipant:
        """A new person; 409 ``name_exists`` only when the actor can already see one of that name."""
        name = _normal(data.name)
        await _lock_name(session, project_id, name)
        if await self.find_visible_by_name(session, project_id, name, (actor,)) is not None:
            raise _name_taken()
        if data.client_id is not None:
            await _require_client(session, project_id, data.client_id, actor)
        row = ExternalParticipant(
            project_id=project_id,
            name=name,
            email=data.email,
            organisation=data.organisation,
            client_id=data.client_id,
            **stamp(actor).columns(),
        )
        session.add(row)
        await session.flush()
        return row

    async def change(
        self, session: AsyncSession, project_id: int, participant_id: int, data: ExternalParticipantUpdate, actor: User
    ) -> ExternalParticipant:
        """Lock and change the person (404 as :meth:`get` with *to_change*, 409 as :meth:`update`).

        A rename takes its locks in the order every other writer of names
        does: the project's guest lock (:func:`lock_guest_changes`, as meeting
        writes take it first), then the advisory locks of the current and the
        new name in key order (:func:`_lock_names`), and only then the row
        lock. Naming a person by name takes the name lock before it
        key-share-locks the row, and a meeting write may hold several rows and
        names; taking the row first could deadlock with either. The current
        name is read before the locks: if a rename commits in between, its
        lock is merely not needed, since every name lock taken after the row lock
        is one already held.
        """
        if data.name is not None:
            await lock_guest_changes(session, project_id)
            current = await session.scalar(
                select(ExternalParticipant.name).where(
                    ExternalParticipant.id == participant_id, ExternalParticipant.project_id == project_id
                )
            )
            await _lock_names(session, project_id, [_normal(data.name), *([current] if current is not None else [])])
        row = await self.get(session, project_id, participant_id, actor, to_change=True)
        return await self.update(session, row, data, actor)

    async def update(
        self, session: AsyncSession, row: ExternalParticipant, data: ExternalParticipantUpdate, actor: User
    ) -> ExternalParticipant:
        """Change the person; a new name may not be one the actor can already see on someone else (409).

        *row* must have been locked by :meth:`change`, which takes the name
        locks first; a rename from a row locked any other way can deadlock.
        """
        fields = data.model_dump(exclude_unset=True)
        if fields.get("client_id") is not None:
            await _require_client(session, row.project_id, fields["client_id"], actor, row.client_id)
        if "name" in fields:
            name = _normal(str(fields["name"]))
            await _lock_name(session, row.project_id, name)
            if await self.find_visible_by_name(session, row.project_id, name, (actor,), other_than=row.id):
                raise _name_taken()
            row.name = name
        for key in ("email", "organisation", "client_id"):
            if key in fields:
                setattr(row, key, fields[key])
        await session.flush()
        return row

    async def delete(self, session: AsyncSession, row: ExternalParticipant) -> None:
        """Delete a person no meeting or chat names (participant, mapped speaker); 409 ``external_participant_in_use``.

        Refused rather than cascading, so deleting never changes meetings the
        actor may not open; the refusal names no meeting.
        """
        # In a meeting as its participant or as the person a speaker of its transcript is mapped to.
        used = await session.scalar(select(_in_use()).where(ExternalParticipant.id == row.id))
        if used:
            raise AppError(
                code="external_participant_in_use",
                message=_("This person takes part in meetings or conversations; remove them from those first."),
                status_code=409,
            )
        await session.delete(row)
        await session.flush()

    async def prune_orphans(self, session: AsyncSession, project_id: int, ids: Sequence[int]) -> int:
        """Delete those of *ids* that no meeting, series or chat names any more; how many went.

        Called when a restricted meeting is deleted or drops people from its
        participants (``MeetingService``), after that change is flushed: a
        person who appeared only in restricted meetings would otherwise be
        "in no meeting" and so shown to every meetings reader of the project.
        A person another meeting still names (participant or mapped speaker),
        or a meeting series (participant or speaker memory), stays. Also called
        when a transcript replace drops mapped speakers, and when a restricted
        series drops or forgets people or is deleted.
        The project's guest lock (:func:`lock_guest_changes`) comes first,
        then the rows are locked, so two such changes at once cannot
        both see the other's meeting and both keep the person, and a request
        naming the person waits (``by_ids`` key-share-locks it) or finds them gone.
        """
        if not ids:
            return 0
        await lock_guest_changes(session, project_id)
        locked = await session.execute(
            select(ExternalParticipant.id)
            .where(ExternalParticipant.id.in_(set(ids)))
            .order_by(ExternalParticipant.id)
            .with_for_update()
        )
        candidates = list(locked.scalars())
        if not candidates:
            return 0
        orphans = list(
            (
                await session.execute(
                    select(ExternalParticipant.id).where(ExternalParticipant.id.in_(candidates), ~_in_use())
                )
            ).scalars()
        )
        if orphans:
            await session.execute(delete(ExternalParticipant).where(ExternalParticipant.id.in_(orphans)))
        return len(orphans)
