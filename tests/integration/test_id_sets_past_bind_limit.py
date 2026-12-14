"""Id sets larger than asyncpg's 32,767 bind parameters are bound as one array.

Each test passes 33,000 ids that do not exist together with a few real ones
and checks the real rows come back: the statement would be refused if the
ids were expanded one parameter each.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in, id_not_in
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.services import notification_email, scheduling_service
from specivo.services.notification_render import NotificationRenderer
from tests.services.test_ai_spend_reports import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Ids no row has: far above any test sequence, still inside ``integer``.
FAKE = frozenset(range(1_600_000_000, 1_600_033_000))


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ib")


async def _journal(db: AsyncSession, w: World) -> Journal:
    journal = Journal(
        issue_id=w.public_issue.id, project_id=w.p.id, user_id=w.mgr.id, sequence=1, notes="Checked the rollout"
    )
    db.add(journal)
    await db.commit()
    return journal


async def test_id_in_and_id_not_in_on_an_integer_column(db_session: AsyncSession, w: World) -> None:
    real = {w.public_issue.id, w.private_issue.id}
    found = (await db_session.execute(select(Issue.id).where(id_in(Issue.id, FAKE | real)))).scalars().all()
    assert set(found) == real
    rest = (
        await db_session.execute(
            select(Issue.id).where(id_in(Issue.id, real), id_not_in(Issue.id, FAKE | {w.private_issue.id}))
        )
    ).scalars()
    assert list(rest) == [w.public_issue.id]


async def test_scheduling_loads_a_graph_seeded_past_the_limit(db_session: AsyncSession, w: World) -> None:
    loaded = await scheduling_service.load_graph(db_session, FAKE | {w.public_issue.id})
    assert set(loaded.issues) == {w.public_issue.id}


async def test_notification_email_reads_journals_past_the_limit(db_session: AsyncSession, w: World) -> None:
    journal = await _journal(db_session, w)
    journals, files = await notification_email._journals_and_files(db_session, set(FAKE) | {journal.id})
    assert set(journals) == {journal.id}
    assert files == {}


async def test_notification_render_reads_visible_issues_past_the_limit(db_session: AsyncSession, w: World) -> None:
    visible = await NotificationRenderer()._visible_issues(db_session, w.admin, set(FAKE) | {w.public_issue.id})
    assert set(visible) == {w.public_issue.id}
