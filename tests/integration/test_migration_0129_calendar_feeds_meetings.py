"""Migration 0129 adds ``meetings`` to the feeds that listed every kind, and its downgrade takes it away.

A feed that lists only meetings keeps that list on downgrade: an empty list
would read as every kind.

The revision's own ``upgrade`` and ``downgrade`` run inside the test's
transaction (an Alembic ``Operations`` context on its connection), over feeds
stored with different kinds; the rollback undoes them.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.calendar_feed import CalendarFeed
from tests.factories.user import UserFactory
from tests.integration.feed_helpers import make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0129_calendar_feeds_meetings.py"
OLD_ALL = ["issues", "recurring", "sprints", "versions"]


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0129", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run(db: AsyncSession, step: str) -> None:
    module = _module()

    def apply(connection) -> None:
        with Operations.context(MigrationContext.configure(connection)):
            getattr(module, step)()

    await db.run_sync(lambda session: apply(session.connection()))
    db.expire_all()


async def test_feeds_listing_every_old_kind_gain_meetings_and_a_meetings_only_feed_never_widens(
    db_session: AsyncSession,
) -> None:
    owner = UserFactory.build(login="mig0129_owner", status="active")
    db_session.add(owner)
    await db_session.flush()
    stored = {
        "all": OLD_ALL,
        "some": ["issues", "sprints"],
        "only_meetings": ["meetings"],
    }
    ids: dict[str, int] = {}
    for name, kinds in stored.items():
        feed, _token = await make_feed(db_session, owner, name=name)
        await db_session.execute(
            update(CalendarFeed)
            .where(CalendarFeed.id == feed.id)
            .values(options={"kinds": kinds, "issue_span": "due", "alarms": False})
        )
        ids[name] = feed.id
    await db_session.commit()

    async def kinds() -> dict[str, list[str]]:
        rows = (await db_session.execute(select(CalendarFeed.id, CalendarFeed.options))).all()
        by_id = {feed_id: options["kinds"] for feed_id, options in rows}
        return {name: by_id[feed_id] for name, feed_id in ids.items()}

    await _run(db_session, "upgrade")
    after = await kinds()
    assert after["all"] == ["issues", "meetings", "recurring", "sprints", "versions"]
    assert after["some"] == ["issues", "sprints"]
    assert after["only_meetings"] == ["meetings"]

    await _run(db_session, "upgrade")  # running it again changes nothing
    assert await kinds() == after

    await _run(db_session, "downgrade")
    before = await kinds()
    assert (
        before["all"] == OLD_ALL and before["some"] == ["issues", "sprints"] and before["only_meetings"] == ["meetings"]
    )
