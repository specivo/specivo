"""Run the requested purge's batches on a rollback-isolated fixture connection."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.conversations import api as conversations
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import project_purge


async def run_batches(session: AsyncSession, project_id: int) -> None:
    await session.commit()
    factory = async_sessionmaker(await session.connection(), expire_on_commit=False)
    await project_purge.ProjectPurger(factory, project_id, project_purge.BATCH_SIZE).run()


async def request_and_purge(session: AsyncSession, project: Project, actor: User) -> None:
    project_id = project.id
    await project_purge.request_purge(session, project, actor, None)
    await run_batches(session, project_id)


async def wait_on_lock(engine: AsyncEngine, pid: int) -> None:
    async with engine.connect() as observer:
        async with asyncio.timeout(5):
            while not await observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):  # noqa: ASYNC110
                await asyncio.sleep(0.01)


async def clean_conversations(session: AsyncSession, project_id: int) -> None:
    for batch in await conversations.project_purge_batches(session):
        while await batch.execute(session, project_id, project_purge.BATCH_SIZE):
            pass
