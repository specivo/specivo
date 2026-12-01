"""External participants: named people without an account, kept per project and reused by name.

A name is unique in its project ignoring case (``uq_external_participants_
project_name``), so "alex kim" on the next meeting finds the "Alex Kim" of the
last one. They are records about people, never principals: nothing grants
them access. Rows carry provenance (who created them, through which key, on
whose behalf). The callers check permissions (``meeting_access``).

Who sees whom: a person in no meeting, or in at least one meeting the
reader may open (:func:`visible_clause`; lists, search, reads, and the ids a
participant list may name). Changing or deleting a person also needs every
meeting they are in to be one the actor may open (:func:`editable_clause`);
anything else is 404, like the meetings themselves.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.user import User
from specivo.schemas.meeting import ExternalParticipantCreate, ExternalParticipantUpdate
from specivo.services.meeting_visibility import visible_meetings_clause
from specivo.services.provenance import stamp

#: The most rows one autocomplete answer lists.
SEARCH_LIMIT_MAX = 100


def _name_taken() -> AppError:
    return AppError(
        code="name_exists",
        message=_("An external participant with this name already exists in the project."),
        status_code=409,
        field="name",
    )


def _uses(*conditions: ColumnElement[bool]) -> ColumnElement[bool]:
    """Whether the person takes part in a meeting meeting *conditions*."""
    return exists(
        select(MeetingParticipant.id)
        .join(Meeting, Meeting.id == MeetingParticipant.meeting_id)
        .where(MeetingParticipant.external_participant_id == ExternalParticipant.id, *conditions)
    )


async def visible_clause(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """The people *reader* may see: in no meeting, or in at least one meeting they may open.

    Someone listed only in meetings the reader may not open would tell them
    who attends those meetings, so they are left out like the meetings.
    """
    return or_(~_uses(), _uses(await visible_meetings_clause(session, reader)))


async def editable_clause(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """The people *reader* may change: in no meeting they may not open (so in no meeting, or only in theirs)."""
    return ~_uses(~await visible_meetings_clause(session, reader))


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
        self, session: AsyncSession, project_id: int, participant_id: int, reader: User, *, to_change: bool = False
    ) -> ExternalParticipant:
        """The person if *reader* may see them (with *to_change*: may open every meeting they are in); else 404."""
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
        """The people of *ids* in the project that *reader* may see."""
        if not ids:
            return {}
        rows = await session.execute(
            select(ExternalParticipant).where(
                ExternalParticipant.project_id == project_id,
                ExternalParticipant.id.in_(set(ids)),
                await visible_clause(session, reader),
            )
        )
        return {row.id: row for row in rows.scalars()}

    async def find_by_name(self, session: AsyncSession, project_id: int, name: str) -> ExternalParticipant | None:
        return await session.scalar(
            select(ExternalParticipant).where(
                ExternalParticipant.project_id == project_id,
                func.lower(ExternalParticipant.name) == name.strip().lower(),
            )
        )

    async def find_or_create(
        self, session: AsyncSession, project_id: int, name: str, actor: User
    ) -> ExternalParticipant:
        """The project's external participant called *name* (any case), created when there is none.

        Two requests naming a new person at once both end with the same row:
        the loser of the insert race reads the winner's.
        """
        name = " ".join(name.split())
        found = await self.find_by_name(session, project_id, name)
        if found is not None:
            return found
        try:
            async with session.begin_nested():
                row = ExternalParticipant(project_id=project_id, name=name, **stamp(actor).columns())
                session.add(row)
                await session.flush()
            return row
        except IntegrityError:
            found = await self.find_by_name(session, project_id, name)
            if found is None:
                raise
            return found

    async def create(
        self, session: AsyncSession, project_id: int, data: ExternalParticipantCreate, actor: User
    ) -> ExternalParticipant:
        name = " ".join(data.name.split())
        if await self.find_by_name(session, project_id, name) is not None:
            raise _name_taken()
        row = ExternalParticipant(
            project_id=project_id,
            name=name,
            email=data.email,
            organisation=data.organisation,
            **stamp(actor).columns(),
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError as exc:
            raise _name_taken() from exc
        return row

    async def update(
        self, session: AsyncSession, row: ExternalParticipant, data: ExternalParticipantUpdate
    ) -> ExternalParticipant:
        fields = data.model_dump(exclude_unset=True)
        if "name" in fields:
            name = " ".join(str(fields["name"]).split())
            other = await self.find_by_name(session, row.project_id, name)
            if other is not None and other.id != row.id:
                raise _name_taken()
            row.name = name
        for key in ("email", "organisation"):
            if key in fields:
                setattr(row, key, fields[key])
        try:
            async with session.begin_nested():
                await session.flush()
        except IntegrityError as exc:
            raise _name_taken() from exc
        return row

    async def delete(self, session: AsyncSession, row: ExternalParticipant) -> None:
        """Delete a person who takes part in no meeting; 409 ``external_participant_in_use`` otherwise.

        Refused rather than cascading, so deleting never changes meetings the
        actor may not open; the refusal names no meeting.
        """
        used = await session.scalar(
            select(MeetingParticipant.id).where(MeetingParticipant.external_participant_id == row.id).limit(1)
        )
        if used is not None:
            raise AppError(
                code="external_participant_in_use",
                message=_("This person takes part in meetings; remove them from those meetings first."),
                status_code=409,
            )
        await session.delete(row)
        await session.flush()
