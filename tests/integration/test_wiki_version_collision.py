"""Two versions written to one wiki page at the same time: a conflict (409) or a wait, never a 500.

A page has one current version (``uq_wiki_contents_current_page``) and one row
per version number (``uq_wiki_contents_page_version``). The editor serialises
on the page's ``lock_version``; something that does not bump it (an import
adding revisions) could write a version while a save is under way.

- A save that collides with such a version gets the editor's conflict error,
  not an integrity error.
- The importer locks the page before it numbers its revisions, so it waits for
  a save under way and numbers after it.

The transactions run on real connections with committed data, so the tests
are ``serial`` and remove their rows at the end. Each interleaving is forced:
one side is seen waiting on a lock (``pg_locks``) before the other commits.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.exceptions import ConflictError
from specivo.importers.load.wiki_loader import lock_page_for_revisions
from specivo.models.project import Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: The test fails rather than hangs if a lock is never released or never waited on.
TIMEOUT = 20


@dataclass
class Page:
    project_id: int
    page_id: int
    lock_version: int
    author: User


@pytest_asyncio.fixture
async def page(db_engine: AsyncEngine) -> AsyncIterator[Page]:
    """A committed page with version 1, in a project of its own; removed afterwards."""
    tag = uuid.uuid4().hex[:6]
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = ProjectFactory.build(key=f"WVC{tag.upper()}", identifier=f"wvc-{tag}", name=f"WVC {tag}")
        author = UserFactory.build(login=f"wvc_author_{tag}", display_name="WVC author", status="active")
        session.add_all([project, author])
        await session.flush()
        wiki = Wiki(project_id=project.id)
        session.add(wiki)
        await session.flush()
        wiki_page = WikiPage(wiki_id=wiki.id, title="Runbook", slug="runbook")
        session.add(wiki_page)
        await session.flush()
        session.add(WikiContent(page_id=wiki_page.id, author_id=author.id, text="Version one.", version=1))
        await session.commit()
        await session.refresh(wiki_page)
        made = Page(project.id, wiki_page.id, wiki_page.lock_version, author)
    try:
        yield made
    finally:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(WikiContent).where(WikiContent.page_id == made.page_id))
            await session.execute(delete(WikiPage).where(WikiPage.id == made.page_id))
            await session.execute(delete(Wiki).where(Wiki.project_id == made.project_id))
            await session.execute(delete(Project).where(Project.id == made.project_id))
            await session.execute(delete(User).where(User.id == made.author.id))
            await session.commit()


async def _pid(session: AsyncSession) -> int:
    return int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)


async def _waits_on_a_lock(engine: AsyncEngine, pid: int) -> None:
    """Return once backend *pid* waits for a lock; fail after :data:`TIMEOUT`."""
    async with engine.connect() as conn:
        for _ in range(TIMEOUT * 20):
            waiting = await conn.scalar(
                text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted"), {"pid": pid}
            )
            if waiting:
                return
            await asyncio.sleep(0.05)
    pytest.fail(f"backend {pid} never waited on a lock")


async def _versions(engine: AsyncEngine, page_id: int) -> list[tuple[int, bool, str]]:
    async with AsyncSession(engine) as session:
        rows = await session.execute(
            select(WikiContent.version, WikiContent.is_current, WikiContent.text)
            .where(WikiContent.page_id == page_id)
            .order_by(WikiContent.version)
        )
        return [(row.version, row.is_current, row.text) for row in rows]


async def _save(engine: AsyncEngine, page: Page, body: str, pid: asyncio.Future[int]) -> str:
    """The editor's save in a transaction of its own: ``saved`` or the error's code."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        pid.set_result(await _pid(session))
        try:
            await WikiService().update_page(session, page.page_id, body, page.author, page.lock_version)
        except ConflictError as exc:
            await session.rollback()
            return exc.code
        await session.commit()
        return "saved"


async def test_a_save_colliding_with_an_unlocked_version_is_a_conflict(db_engine: AsyncEngine, page: Page) -> None:
    """A version written without the page lock takes number 2 first: the save waits, then gets a 409."""
    pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    save: asyncio.Task[Any] | None = None
    async with AsyncSession(db_engine) as writer:
        writer.add(WikiContent(page_id=page.page_id, author_id=page.author.id, text="Imported two.", version=2))
        await writer.flush()
        try:
            save = asyncio.create_task(_save(db_engine, page, "Edited two.", pid))
            await _waits_on_a_lock(db_engine, await asyncio.wait_for(pid, TIMEOUT))
            await writer.commit()
            outcome = await asyncio.wait_for(save, TIMEOUT)
        finally:
            if save is not None and not save.done():
                save.cancel()
    assert outcome == ConflictError().code
    assert await _versions(db_engine, page.page_id) == [(1, False, "Version one."), (2, True, "Imported two.")]


async def test_the_importer_waits_for_a_save_under_way_and_numbers_after_it(db_engine: AsyncEngine, page: Page) -> None:
    """The save holds the page; the import's lock waits for its commit, then reads number 2 as taken."""

    async def _import(pid: asyncio.Future[int]) -> int:
        async with AsyncSession(db_engine) as session:
            pid.set_result(await _pid(session))
            locked, number = await lock_page_for_revisions(session, page.page_id)
            assert locked is not None
            session.add(WikiContent(page_id=page.page_id, author_id=page.author.id, text="Imported.", version=number))
            await session.commit()
            return number

    pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    task: asyncio.Task[int] | None = None
    async with AsyncSession(db_engine) as editor:
        await WikiService().update_page(editor, page.page_id, "Edited two.", page.author, page.lock_version)
        try:
            task = asyncio.create_task(_import(pid))
            await _waits_on_a_lock(db_engine, await asyncio.wait_for(pid, TIMEOUT))
            await editor.commit()
            number = await asyncio.wait_for(task, TIMEOUT)
        finally:
            if task is not None and not task.done():
                task.cancel()
    assert number == 3
    assert await _versions(db_engine, page.page_id) == [
        (1, False, "Version one."),
        (2, False, "Edited two."),
        (3, True, "Imported."),
    ]
