"""Renaming an external participant while a participant list names them: both finish, no deadlock.

Naming a person by name (``find_or_create``, through a meeting's participant
list) takes the name's advisory lock and then share-locks the person's row.
A rename locks the row to change it and renames it under the name lock, so
it must take the name locks (old and new name) before the row lock, or the
two wait for each other and PostgreSQL aborts one (a 500).

The two requests run on two real connections with committed data, so the
test is ``serial`` and removes its rows at the end. The rename takes its
locks the way the PATCH route does, then holds its transaction open while
the participant list starts; only then does it rename and commit.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.meeting import ExternalParticipant
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.schemas.meeting import ExternalParticipantUpdate, ParticipantIn
from specivo.services import meeting_participants
from specivo.services.external_participant_service import ExternalParticipantService
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: How long the participant list gets to reach its lock wait before the rename goes on.
SETTLE = 0.5
#: The test fails rather than hangs if a lock is never released.
TIMEOUT = 20


@dataclass
class Cast:
    project_id: int
    guest_id: int
    renamer: User
    lister: User


@pytest_asyncio.fixture
async def cast(db_engine: AsyncEngine) -> AsyncIterator[Cast]:
    """A project with meetings, two non-admin members who manage meetings, and the guest "Alex Kim"."""
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = ProjectFactory.build(key="GRL", identifier="grl", name="GRL project")
        session.add(project)
        await session.flush()
        session.add(EnabledModule(project_id=project.id, name="meetings"))
        role = Role(
            name="GRL Editor",
            permissions=["view_issues", "view_meetings", "manage_meetings"],
            builtin=0,
            issues_visibility="default",
        )
        renamer = UserFactory.build(login="grl_renamer", display_name="GRL renamer", status="active")
        lister = UserFactory.build(login="grl_lister", display_name="GRL lister", status="active")
        session.add_all([role, renamer, lister])
        await session.flush()
        for user in (renamer, lister):
            member = Member(user_id=user.id, project_id=project.id)
            session.add(member)
            await session.flush()
            session.add(MemberRole(member_id=member.id, role_id=role.id))
        guest = ExternalParticipant(project_id=project.id, name="Alex Kim", created_by_id=renamer.id)
        session.add(guest)
        await session.commit()
        ids = Cast(project.id, guest.id, renamer, lister)
    try:
        yield ids
    finally:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(ExternalParticipant).where(ExternalParticipant.project_id == ids.project_id))
            members = select(Member.id).where(Member.project_id == ids.project_id)
            await session.execute(delete(MemberRole).where(MemberRole.member_id.in_(members)))
            await session.execute(delete(Member).where(Member.project_id == ids.project_id))
            await session.execute(delete(EnabledModule).where(EnabledModule.project_id == ids.project_id))
            await session.execute(delete(Role).where(Role.name == "GRL Editor"))
            await session.execute(delete(User).where(User.id.in_([ids.renamer.id, ids.lister.id])))
            await session.execute(delete(Project).where(Project.id == ids.project_id))
            await session.commit()


async def _name_a_participant(engine: AsyncEngine, cast: Cast, name: str) -> list[meeting_participants.Wanted]:
    """A meeting write naming *name* in its participant list (guest lock, name lock, row share lock), committed."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        wanted = await meeting_participants.resolve(
            session, cast.project_id, [ParticipantIn(external_name=name)], cast.lister
        )
        await session.commit()
        return wanted


async def _waiting_backends(engine: AsyncEngine) -> int:
    """How many other backends of this database wait for a lock."""
    async with engine.connect() as conn:
        return int(
            await conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
                )
            )
            or 0
        )


async def test_a_case_only_rename_and_a_participant_list_naming_the_person_both_finish(
    db_engine: AsyncEngine, cast: Cast
) -> None:
    service = ExternalParticipantService()
    async with AsyncSession(db_engine, expire_on_commit=False) as renaming:
        # As the PATCH route does: the person, locked to change, with the names locked first.
        row = await service.get(
            renaming, cast.project_id, cast.guest_id, cast.renamer, to_change=True, rename_to="alex kim"
        )
        naming = asyncio.create_task(_name_a_participant(db_engine, cast, "Alex Kim"))
        await asyncio.sleep(SETTLE)
        assert not naming.done()  # it waits for the rename, holding nothing the rename needs
        assert await _waiting_backends(db_engine) == 1
        await service.update(renaming, row, ExternalParticipantUpdate(name="alex kim"), cast.renamer)
        await renaming.commit()
    wanted = await asyncio.wait_for(naming, TIMEOUT)

    # The list found the renamed person: one person, the new spelling, nobody created beside them.
    assert [w.key for w in wanted] == [("external", cast.guest_id)]
    async with AsyncSession(db_engine) as session:
        names = list(
            await session.scalars(
                select(ExternalParticipant.name).where(ExternalParticipant.project_id == cast.project_id)
            )
        )
        assert names == ["alex kim"]


async def test_two_renames_swapping_names_queue_instead_of_deadlocking(db_engine: AsyncEngine, cast: Cast) -> None:
    """Each rename locks its old and new name, in one order, so two renames over the same names cannot cross.

    X "Alex Kim" -> "Nok Sriwan" and Y "Nok Sriwan" -> "Alex Kim": each new name is the other's, so both
    are refused with 409 ``name_exists`` (each sees the other still holding it), one after the other.
    """
    service = ExternalParticipantService()
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        other = ExternalParticipant(project_id=cast.project_id, name="Nok Sriwan", created_by_id=cast.renamer.id)
        session.add(other)
        await session.commit()
        other_id = other.id

    async def rename(guest_id: int, new: str, pause: float) -> str:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            row = await service.get(session, cast.project_id, guest_id, cast.renamer, to_change=True, rename_to=new)
            await asyncio.sleep(pause)
            try:
                await service.update(session, row, ExternalParticipantUpdate(name=new), cast.renamer)
            except AppError as exc:
                await session.rollback()
                return exc.code
            await session.commit()
            return "renamed"

    first = asyncio.create_task(rename(cast.guest_id, "Nok Sriwan", SETTLE))
    await asyncio.sleep(SETTLE / 5)
    second = asyncio.create_task(rename(other_id, "Alex Kim", 0))
    await asyncio.sleep(SETTLE / 2)
    assert not second.done()  # queued behind the first, on the names
    outcomes = await asyncio.wait_for(asyncio.gather(first, second), TIMEOUT)

    assert outcomes == ["name_exists", "name_exists"]
    async with AsyncSession(db_engine) as session:
        rows = dict(
            (
                await session.execute(
                    select(ExternalParticipant.id, ExternalParticipant.name).where(
                        ExternalParticipant.project_id == cast.project_id
                    )
                )
            ).all()
        )
        assert rows == {cast.guest_id: "Alex Kim", other_id: "Nok Sriwan"}
