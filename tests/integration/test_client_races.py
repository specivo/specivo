"""Writes of clients at the same time: one of two stale updates loses, and nothing ends in a deadlock or a 500.

On real connections with committed rows, so ``serial``; the rows are removed at the end.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.client import Client, ClientProject
from specivo.models.member import Member
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.schemas.client import ClientCreate, ClientProjectIn, ClientProjectsReplace, ClientUpdate
from specivo.services import client_service, project_purge
from specivo.services.client_service import ClientService
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory
from tests.integration.meeting_world import join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

TIMEOUT = 20
_clients = ClientService()

type Act = Callable[[AsyncSession, User], Awaitable[Client]]


class Cast:
    def __init__(self, engine: AsyncEngine, tag: str, keys: list[str], admin_id: int, member_id: int) -> None:
        self.engine, self.tag, self.keys, self.admin_id = engine, tag, keys, admin_id
        self.member_id = member_id

    def name(self, words: str) -> str:
        return f"{words} {self.tag}"

    def projects(self, *order: int, dedicated: bool = False) -> list[ClientProjectIn]:
        return [ClientProjectIn(key=self.keys[i], dedicated=dedicated) for i in order]

    async def make(self, words: str) -> Client:
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            admin = await session.get_one(User, self.admin_id)
            data = ClientCreate(name=self.name(words), projects=self.projects(0))
            made = await _clients.create(session, data, admin)
            await session.commit()
            return made

    async def together(self, first: Act, second: Act) -> list[Any]:
        """*first* up to its commit, then *second*, which has to wait for it; what each came to."""
        async with (
            AsyncSession(self.engine, expire_on_commit=False) as one,
            AsyncSession(self.engine, expire_on_commit=False) as two,
        ):
            done = await first(one, await one.get_one(User, self.admin_id))
            pid = int(await two.scalar(text("SELECT pg_backend_pid()")) or 0)
            waiting = asyncio.create_task(self._finish(two, second))
            await self._until_blocked(pid)
            await one.commit()
            return [done, await asyncio.wait_for(waiting, TIMEOUT)]

    async def _finish(self, session: AsyncSession, act: Act) -> Any:
        try:
            made = await act(session, await session.get_one(User, self.admin_id))
            await session.commit()
        except AppError as exc:
            return exc.code
        return made

    async def _until_blocked(self, pid: int) -> None:
        async with self.engine.connect() as conn:
            for _ in range(TIMEOUT * 20):
                if await conn.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
                    return
                await asyncio.sleep(0.05)
        pytest.fail("the second write never waited for the first")


async def _as(session: AsyncSession, user_id: int, act: Callable[[User], Awaitable[Client]]) -> Client:
    return await act(await session.get_one(User, user_id))


@pytest_asyncio.fixture
async def cast(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Cast]:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    tag = uuid.uuid4().hex[:6]
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        projects = [
            ProjectFactory.build(key=f"CR{n}{tag.upper()}", identifier=f"cr{n}-{tag}", name=f"CR {n} {tag}")
            for n in range(2)
        ]
        admin = AdminUserFactory.build(login=f"cr_admin_{tag}", display_name="CR admin", status="active")
        member = UserFactory.build(login=f"cr_member_{tag}", display_name="CR member", status="active")
        role = Role(name=f"CR {tag}", permissions=["view_issues", "manage_clients"], builtin=0)
        session.add_all([*projects, admin, member, role])
        await session.flush()
        for project in projects:
            await join(session, member, project, role)
        session.add_all([EnabledModule(project_id=p.id, name="issue_tracking") for p in projects])
        await session.commit()
    ids = [p.id for p in projects]
    try:
        yield Cast(db_engine, tag, [p.key for p in projects], admin.id, member.id)
    finally:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(Client).where(Client.name.endswith(tag)))
            await session.execute(delete(EnabledModule).where(EnabledModule.project_id.in_(ids)))
            await session.execute(delete(Project).where(Project.id.in_(ids)))
            await session.execute(delete(User).where(User.id.in_([admin.id, member.id])))
            await session.execute(delete(Role).where(Role.id == role.id))
            await session.commit()


async def test_of_two_updates_at_one_version_the_second_is_refused(cast: Cast) -> None:
    made = await cast.make("Harbour Lines")

    def rename(words: str) -> Act:
        data = ClientUpdate(name=cast.name(words), lock_version=made.lock_version)
        return lambda session, admin: _clients.update(session, made.key, data, admin)

    first, second = await cast.together(rename("Harbour Group"), rename("Harbour Holding"))
    assert first.name == cast.name("Harbour Group") and second == "conflict_lock_version"
    async with AsyncSession(cast.engine) as session:
        assert await session.scalar(select(Client.name).where(Client.id == made.id)) == cast.name("Harbour Group")


async def test_a_project_two_clients_want_at_once_goes_to_the_first(cast: Cast) -> None:
    ones = [await cast.make("Harbour Lines"), await cast.make("Orchard Foods")]

    def dedicate(made: Client, *order: int) -> Act:
        data = ClientProjectsReplace(projects=cast.projects(*order, dedicated=True), lock_version=made.lock_version)
        return lambda session, admin: _clients.replace_projects(session, made.key, data, admin)

    _first, second = await cast.together(dedicate(ones[0], 0, 1), dedicate(ones[1], 1, 0))
    assert second == "project_dedicated"
    async with AsyncSession(cast.engine) as session:
        owners = await session.scalars(
            select(ClientProject.client_id).where(
                ClientProject.dedicated, ClientProject.client_id.in_([one.id for one in ones])
            )
        )
        assert list(owners) == [ones[0].id] * 2


async def test_writes_naming_one_project_queue_for_it(cast: Cast) -> None:
    """They would deadlock if each could write its own link first and then wait for the other's."""
    async with AsyncSession(cast.engine) as session:
        ids = list(await session.scalars(select(Project.id).where(Project.key.in_(cast.keys)).order_by(Project.id)))

    def lock(project_ids: list[int]) -> Act:
        return lambda session, _admin: client_service._lock_projects(session, project_ids)  # type: ignore[return-value]

    assert await cast.together(lock(ids), lock(ids[1:])) == [None, None]


@pytest.mark.parametrize("delete_first", [True, False])
async def test_a_home_project_deleted_while_the_links_change(cast: Cast, delete_first: bool) -> None:
    """Both write the client: the delete clears its home. They take the project first, so neither deadlocks."""
    made = await cast.make("Harbour Lines")

    async def remove(session: AsyncSession, admin: User) -> Any:
        project = await session.scalar(select(Project).where(Project.key == cast.keys[0]))
        assert project is not None
        await project_purge.request_purge(session, project, admin, None)
        return project.id

    def link(session: AsyncSession, admin: User) -> Awaitable[Client]:
        data = ClientProjectsReplace(projects=cast.projects(0, 1), lock_version=made.lock_version)
        return _clients.replace_projects(session, made.key, data, admin)

    ends = await cast.together(*((remove, link) if delete_first else (link, remove)))
    if delete_first:
        assert ends[1] == "validation_error"
    await project_purge.purge(cast.engine, ends[0 if delete_first else 1])
    async with AsyncSession(cast.engine) as session:
        assert await session.scalar(select(Client.home_project_id).where(Client.id == made.id)) is None


@pytest.mark.parametrize("deleted", [0, 1])
async def test_a_home_that_moves_while_the_old_or_the_new_one_is_deleted(cast: Cast, deleted: int) -> None:
    async with AsyncSession(cast.engine, expire_on_commit=False) as session:
        admin = await session.get_one(User, cast.admin_id)
        data = ClientCreate(name=cast.name("Harbour Lines"), projects=cast.projects(0, 1))
        made = await _clients.create(session, data, admin)
        await session.commit()

    async def remove(session: AsyncSession, admin: User) -> Any:
        project = await session.scalar(select(Project).where(Project.key == cast.keys[deleted]))
        assert project is not None
        await project_purge.request_purge(session, project, admin, None)
        return project.id

    def move(session: AsyncSession, admin: User) -> Awaitable[Client]:
        data = ClientUpdate(home_project=cast.keys[1], lock_version=made.lock_version)
        return _clients.update(session, made.key, data, admin)

    if deleted == 1:
        # The request waits for the project that is becoming the home.
        _, removed = await cast.together(move, remove)
    else:
        # The request can hide the old home while the move still holds the client lock.
        async with (
            AsyncSession(cast.engine) as moving,
            AsyncSession(cast.engine) as deleting,
        ):
            await move(moving, await moving.get_one(User, cast.admin_id))
            admin = await deleting.get_one(User, cast.admin_id)
            removed = await asyncio.wait_for(remove(deleting, admin), TIMEOUT)
            await deleting.commit()
            await moving.commit()
    await project_purge.purge(cast.engine, removed)
    async with AsyncSession(cast.engine) as session:
        home = await session.scalar(
            select(Project.key).join(Client, Client.home_project_id == Project.id).where(Client.id == made.id)
        )
    assert home == (cast.keys[1] if deleted == 0 else None)


async def test_a_new_home_deleted_before_the_client_moves_there(cast: Cast) -> None:
    async with AsyncSession(cast.engine, expire_on_commit=False) as session:
        admin = await session.get_one(User, cast.admin_id)
        data = ClientCreate(name=cast.name("Harbour Lines"), projects=cast.projects(0, 1))
        made = await _clients.create(session, data, admin)
        await session.commit()
    fields: list[str | None] = []

    async def remove(session: AsyncSession, admin: User) -> Any:
        project = await session.scalar(select(Project).where(Project.key == cast.keys[1]))
        assert project is not None
        await project_purge.request_purge(session, project, admin, None)
        return project.id

    async def move(session: AsyncSession, admin: User) -> Client:
        data = ClientUpdate(home_project=cast.keys[1], lock_version=made.lock_version)
        try:
            return await _clients.update(session, made.key, data, admin)
        except AppError as exc:
            fields.append(exc.field)
            raise

    removed, second = await cast.together(remove, move)
    assert isinstance(removed, int) and second == "validation_error"
    assert fields == ["home_project"]


@pytest.mark.parametrize("creates", [False, True])
async def test_a_role_taken_away_while_a_write_waits_counts(cast: Cast, creates: bool) -> None:
    made = await cast.make("Harbour Lines")
    project_id = made.home_project_id

    async def demote(session: AsyncSession, admin: User) -> Any:
        await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update(key_share=True))
        await session.scalar(select(Client.id).where(Client.id == made.id).with_for_update())
        await session.execute(delete(Member).where(Member.project_id == project_id, Member.user_id == cast.member_id))
        return "out"

    def write(session: AsyncSession, admin: User) -> Awaitable[Client]:
        name = cast.name("Harbour Group")
        if creates:
            new = ClientCreate(name=name, projects=cast.projects(0))
            return _as(session, cast.member_id, lambda user: _clients.create(session, new, user))
        data = ClientUpdate(name=name, lock_version=made.lock_version)
        return _as(session, cast.member_id, lambda user: _clients.update(session, made.key, data, user))

    assert await cast.together(demote, write) == ["out", "permission_denied"]


async def test_two_names_with_one_key_get_two_keys(cast: Cast) -> None:
    def create(name: str) -> Act:
        data = ClientCreate(name=name, projects=cast.projects(0))
        return lambda session, admin: _clients.create(session, data, admin)

    first, second = await cast.together(create(cast.name("Harbour Lines")), create(cast.name("Harbour-Lines")))
    assert first.key == f"harbour-lines-{cast.tag}"
    assert second.key != first.key and second.key.startswith(first.key)
