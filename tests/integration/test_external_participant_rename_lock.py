"""Renaming an external participant while a meeting write names them: both finish, no deadlock.

Naming a person by name (``find_or_create``, through a meeting's participant
list) takes the name's advisory lock and then share-locks the person's row;
a meeting write takes the project's guest lock first and may hold several
rows and names. A rename (``ExternalParticipantService.change``, the PATCH
route) must therefore take the guest lock, then the name locks (old and new
name, in key order), and only then the row lock, or the two can wait for
each other and PostgreSQL aborts one (a 500).

The transactions run on real connections with committed data, so the tests
are ``serial`` and remove their rows at the end. Each interleaving is forced:
one side is held at a known point, and the other is seen waiting on an
advisory lock (``pg_locks``) before the first goes on.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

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
from specivo.services.external_participant_service import ExternalParticipantService, lock_guest_changes
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: The test fails rather than hangs if a lock is never released or never waited on.
TIMEOUT = 20


@dataclass
class Cast:
    project_id: int
    guest_id: int
    renamer: User
    lister: User


@pytest_asyncio.fixture
async def cast(db_engine: AsyncEngine) -> AsyncIterator[Cast]:
    """A project with meetings, two non-admin members who manage meetings, and the guest "Alex Kim".

    The keys carry a random suffix, so rows a killed run left behind never block the next one.
    """
    tag = uuid.uuid4().hex[:6]
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = ProjectFactory.build(key=f"GRL{tag.upper()}", identifier=f"grl-{tag}", name=f"GRL {tag}")
        session.add(project)
        await session.flush()
        session.add(EnabledModule(project_id=project.id, name="meetings"))
        role = Role(
            name=f"GRL Editor {tag}",
            permissions=["view_issues", "view_meetings", "manage_meetings"],
            builtin=0,
            issues_visibility="default",
        )
        renamer = UserFactory.build(login=f"grl_renamer_{tag}", display_name="GRL renamer", status="active")
        lister = UserFactory.build(login=f"grl_lister_{tag}", display_name="GRL lister", status="active")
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
        role_id = role.id
    try:
        yield ids
    finally:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(ExternalParticipant).where(ExternalParticipant.project_id == ids.project_id))
            members = select(Member.id).where(Member.project_id == ids.project_id)
            await session.execute(delete(MemberRole).where(MemberRole.member_id.in_(members)))
            await session.execute(delete(Member).where(Member.project_id == ids.project_id))
            await session.execute(delete(EnabledModule).where(EnabledModule.project_id == ids.project_id))
            await session.execute(delete(Role).where(Role.id == role_id))
            await session.execute(delete(User).where(User.id.in_([ids.renamer.id, ids.lister.id])))
            await session.execute(delete(Project).where(Project.id == ids.project_id))
            await session.commit()


async def _pid(session: AsyncSession) -> int:
    return int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)


async def _waits_on_advisory_lock(engine: AsyncEngine, pid: int) -> None:
    """Return once backend *pid* waits for an advisory lock; fail after :data:`TIMEOUT`."""
    async with engine.connect() as conn:
        for _ in range(TIMEOUT * 20):
            waiting = await conn.scalar(
                text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND locktype = 'advisory' AND NOT granted"),
                {"pid": pid},
            )
            if waiting:
                return
            await asyncio.sleep(0.05)
    pytest.fail(f"backend {pid} never waited on an advisory lock")


async def _settled(*tasks: asyncio.Task[Any]) -> list[Any]:
    """The results of *tasks*, each awaited even when one fails, so none outlives the test's cleanup."""
    results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), TIMEOUT)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


def _held_before_update(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold :meth:`ExternalParticipantService.update` (all locks of :meth:`change` taken) until *go* is set."""
    locked, go = asyncio.Event(), asyncio.Event()
    real = ExternalParticipantService.update

    async def held(self: ExternalParticipantService, *args: Any, **kwargs: Any) -> ExternalParticipant:
        locked.set()
        await go.wait()
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(ExternalParticipantService, "update", held)
    return locked, go


async def _rename(engine: AsyncEngine, cast: Cast, guest_id: int, new: str, pid: asyncio.Future[int]) -> str:
    """The PATCH route's rename in a transaction of its own: ``renamed`` or the refusal's code."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        pid.set_result(await _pid(session))
        try:
            await ExternalParticipantService().change(
                session, cast.project_id, guest_id, ExternalParticipantUpdate(name=new), cast.renamer
            )
        except AppError as exc:
            await session.rollback()
            return exc.code
        await session.commit()
        return "renamed"


async def _in_meeting_write(
    engine: AsyncEngine, cast: Cast, pid: asyncio.Future[int], body: Callable[[AsyncSession], Awaitable[Any]]
) -> Any:
    """*body* in a transaction of its own, committed."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        pid.set_result(await _pid(session))
        result = await body(session)
        await session.commit()
        return result


async def _names(engine: AsyncEngine, cast: Cast) -> dict[int, str]:
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(ExternalParticipant.id, ExternalParticipant.name).where(
                ExternalParticipant.project_id == cast.project_id
            )
        )
        return {int(gid): str(name) for gid, name in rows.all()}


async def test_a_case_only_rename_and_a_participant_list_naming_the_person_both_finish(
    db_engine: AsyncEngine, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename holds its locks and the row; the list naming "Alex Kim" waits (guest lock), then finds them."""
    locked, go = _held_before_update(monkeypatch)
    renamer_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    lister_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    rename = asyncio.create_task(_rename(db_engine, cast, cast.guest_id, "alex kim", renamer_pid))
    naming: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(locked.wait(), TIMEOUT)
        naming = asyncio.create_task(
            _in_meeting_write(
                db_engine,
                cast,
                lister_pid,
                lambda s: meeting_participants.resolve(
                    s, cast.project_id, [ParticipantIn(external_name="Alex Kim")], cast.lister
                ),
            )
        )
        await _waits_on_advisory_lock(db_engine, await asyncio.wait_for(lister_pid, TIMEOUT))
    finally:
        go.set()
        outcome, wanted = await _settled(rename, *([naming] if naming else []))

    assert outcome == "renamed"
    # The list found the renamed person: one person, the new spelling, nobody created beside them.
    assert [w.key for w in wanted] == [("external", cast.guest_id)]
    assert await _names(db_engine, cast) == {cast.guest_id: "alex kim"}


async def test_a_rename_waits_for_a_meeting_write_holding_the_person_and_naming_the_new_name(
    db_engine: AsyncEngine, cast: Cast
) -> None:
    """A meeting write names X by id (share-locking X), then "Nok Sriwan" by name, while X is renamed to it.

    The rename waits on the project's guest lock before it takes any name or
    row lock, so the meeting write finishes (creating "Nok Sriwan") and the
    rename is then refused with 409 ``name_exists``.
    """
    service = ExternalParticipantService()
    holding, go = asyncio.Event(), asyncio.Event()
    lister_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    renamer_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def body(session: AsyncSession) -> int:
        await lock_guest_changes(session, cast.project_id)
        assert cast.guest_id in await service.by_ids(session, cast.project_id, [cast.guest_id], cast.lister)
        holding.set()
        await go.wait()
        return (await service.find_or_create(session, cast.project_id, "Nok Sriwan", cast.lister)).id

    meeting = asyncio.create_task(_in_meeting_write(db_engine, cast, lister_pid, body))
    rename: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(holding.wait(), TIMEOUT)
        rename = asyncio.create_task(_rename(db_engine, cast, cast.guest_id, "Nok Sriwan", renamer_pid))
        await _waits_on_advisory_lock(db_engine, await asyncio.wait_for(renamer_pid, TIMEOUT))
    finally:
        go.set()
        created, *outcome = await _settled(meeting, *([rename] if rename else []))

    assert outcome == ["name_exists"]
    assert await _names(db_engine, cast) == {cast.guest_id: "Alex Kim", created: "Nok Sriwan"}


async def test_two_renames_over_the_same_names_queue_instead_of_deadlocking(
    db_engine: AsyncEngine, cast: Cast, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X "Alex Kim" -> "Nok Sriwan" and Y "Nok Sriwan" -> "Alex Kim": the second waits for the first's locks.

    Each new name is the other's, so both are refused with 409 ``name_exists``
    one after the other and nothing changes. Before the fix the first held
    X's row and the second Y's, and each waited for the other's name lock.
    """
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        other = ExternalParticipant(project_id=cast.project_id, name="Nok Sriwan", created_by_id=cast.renamer.id)
        session.add(other)
        await session.commit()
        other_id = other.id
    locked, go = _held_before_update(monkeypatch)
    first_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    second_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    first = asyncio.create_task(_rename(db_engine, cast, cast.guest_id, "Nok Sriwan", first_pid))
    second: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(locked.wait(), TIMEOUT)
        locked.clear()
        second = asyncio.create_task(_rename(db_engine, cast, other_id, "Alex Kim", second_pid))
        await _waits_on_advisory_lock(db_engine, await asyncio.wait_for(second_pid, TIMEOUT))
    finally:
        go.set()
        outcomes = await _settled(first, *([second] if second else []))

    assert outcomes == ["name_exists", "name_exists"]
    assert await _names(db_engine, cast) == {cast.guest_id: "Alex Kim", other_id: "Nok Sriwan"}
